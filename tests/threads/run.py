#!/usr/bin/env python3
"""Real compiled multi-threaded Mio programs on Linux x86-64 (OS threads registered with the collector).

Each program in this directory is built with the native CLI ($MIO_CI_MIO or --mio) for linux-amd64, normally and with --gc-stress, and
executed repeatedly. Every run must exit 0 and print exactly the expected output; a hang (timeout), a crash or one differing byte fails.
Repetition is deliberate: a race in registration, the stop-the-world handshake or the heap lock shows up as an occasional wrong total,
a deadlock or a crash, not as a deterministic failure. On any other host the result is NOT_RUN (never PASS).

Programs (expected output):
  basic        start / join / result through a handle
  gc_stress    5 mutators building linked structures; threaded total == sequential total; main blocked in join during collections
  captures     entry closures and the data they capture survive collections after the creator dropped every other reference
  nested       threads starting and joining threads, three levels deep
  many         32 thread lifetimes (8 at a time x 4 rounds), more than the cores
  reclaim      ~19 GiB of garbage through an 8 GiB heap from 5 threads: only finishes if concurrent collections reclaim memory
  channel_*    zero-copy channels (kiso/thread): producer/consumer, close and failed-send hand-back, shared sub-objects / cycles / deep and
               large graphs, 3 producers x 3 consumers; reject_*: compile-time rejection of use after send, live alias, double send
  socket_gc_progress  GC runs while workers wait in TCP read/write/accept and indefinite Reactor poll
"""
import argparse
import os
from pathlib import Path
import platform
import shutil
import subprocess
import sys
import tempfile

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
PROGRAMS = {
    "basic": b"hai\n7\n500500\n2001000\n4501500\n",
    "gc_stress": b"hai\n84768000\n",
    "captures": b"80000\n4950\n31950\n",
    "nested": b"776050\nhai\n",
    "many": b"4024056\n" * 4,
    "reclaim": b"300000\n",
    "channel_basic": b"50\n2600\n50\n",
    "channel_close": b"hai\n24\nhai\n33\niie\n11\nhai\n",
    "channel_forward": b"84\n",
    "channel_graphs": b"99\n1\n2000\n399980000\nhai\n3\n",
    "channel_mpmc": b"600\n1379100\n",
    "channel_concurrent_alloc": b"concurrent channel allocation: ok\n",
    "fs_concurrent_open": b"1024\n",
    "control_word_limits": b"-22\n-22\nhai\n9\n",
    "summary_copy": b"198\n5\n",
    "alloc_cache": b"83\n0\n4\nhai\n",
    "stack_reuse": b"0\n200\n",
    # Stage one hardening (docs/threading-stages.md)
    "lifecycle_cycles": b"252000\n0\n126000\n",
    "invalid_handles": b"-22\n-22\n-22\niie\nhai\n7\niie\nhai\niie\n7\nhai\n-5\n",
    "concurrent_join": b"hai\niie\niie\n23\n-22\n7\n",
    "socket_gc_progress": b"20000\n107\nhai\n20000\nhai\nhai\n20000\n1\nhai\n20000\n1\nhai\n",
    "creation_limit": b"hai\nhai\nhai\nhai\n1\n",
    "shutdown_active": b"199990000\nhai\n",
    "channel_races": b"80\n",
    "gc_lifecycle": b"913200\n",
    "channel_lifecycle": b"2000\nhai\n9\nhai\n1\n",
    # Heap-exclusion classification: Epoch-free scalar/read opcodes beside Epoch-owning mutations (docs/darwin-thread-heap-exclusion-design.md)
    "heap_epochs": b"hai\nhai\nhai\nhai\n4266394162\n",
    # Bounded epoch retention: long straight-line allocation runs on four threads, compared with the sequential result
    "epoch_retention": b"hai\nhai\nhai\nhai\n108827160\n",
    # Heap-access audit regressions (array growth/read and transfer, captured cell references, nullable boxing, nested initialization)
    "heap_invariants": b"hai\nhai\nhai\nhai\n310242027\n",
    "alloc_lock": b"hai\nhai\nhai\nhai\nhai\n1349806440710\n",
    # Small-workload variant of alloc_lock with managed fields, enums and in-place mutation: the program of the Darwin lock-stress image (design doc section 12)
    "alloc_lock_stress": b"hai\nhai\nhai\nhai\nhai\n3047825\n",
    "alloc_lock_wait": b"hai\nhai\nhai\n",
}
# Programs whose process must be killed by a fault (the guard page of a thread stack): name -> (stdout before the fault, signal number)
FAULTS = {"stack_overflow": (b"hai\n", 11)}
HEAVY = {"lifecycle_cycles", "creation_limit", "shutdown_active", "socket_gc_progress"}   # fewer repetitions

# Programs that must be REJECTED by the compiler, with the diagnostic code that must appear: ownership is checked at compile time.
NEGATIVE = {"reject_use_after_send": "E0702", "reject_alias_send": "E0704", "reject_double_send": "E0703",
            "reject_escape_global": "E0701"}
STRESS_SKIPPED = {"alloc_lock", "reclaim", "lifecycle_cycles", "creation_limit", "shutdown_active"}   # stress collects on every allocation: 19 GiB of garbage (reclaim) or thousands of threads would take far too long


def check_descriptor_lease(mio, bunko_root, work):
    # Build the same private emitter used by the reference-VM unit test, with a
    # native entry point that writes its ELF image into this temporary directory.
    source = work / "descriptor-lease-source"
    source.mkdir()
    lowering = Path(bunko_root) / "kiso/aot/lowerlinux"
    fixture = lowering / "descriptor_lease_test.mio"
    for path in sorted(lowering.glob("*.mio")):
        if not path.name.endswith("_test.mio"):
            shutil.copy2(path, source)
    shutil.copy2(fixture, source / "descriptor_lease_fixture.mio")
    shutil.copy2(HERE / "descriptor_lease.mio", source / "main.mio")

    generator = work / "descriptor-lease-generator"
    image = work / "descriptor-lease"
    try:
        for label, command, timeout in (
            ("build", [mio, "build", str(source), "--target=linux-amd64", "--bunko-root", bunko_root, "-o", str(generator)], 900),
            ("generate", [generator, image], 30),
            ("execute", [image], 5),
        ):
            if label == "execute":
                image.chmod(0o700)
            result = subprocess.run(command, capture_output=True, timeout=timeout)
            if result.returncode or (label == "execute" and (result.stdout or result.stderr)):
                return f"{label}: exit={result.returncode} stdout={result.stdout[-400:]!r} stderr={result.stderr[-400:]!r}"
    except (OSError, subprocess.TimeoutExpired) as error:
        return f"{label}: {error}"
    return ""


def check_fs_handle_cleanup(image):
    import resource

    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    needed = 4096 + 4  # full Mio table, stdin/stdout/stderr and one rejected open

    def raise_file_limit():
        resource.setrlimit(resource.RLIMIT_NOFILE, (needed, hard))

    failures = []
    for kind in ("directory", "file", "iteration", "iteration-interrupted"):
        if kind == "file" and hard != resource.RLIM_INFINITY and hard < needed:
            print(f"fs_handle_cleanup file: SKIP (RLIMIT_NOFILE hard limit {hard} below {needed})")
            continue
        setup = raise_file_limit if kind == "file" and soft != resource.RLIM_INFINITY and soft < needed else None
        command = [image, kind]
        if kind in ("iteration", "iteration-interrupted"):
            strace = shutil.which("strace")
            if strace is None:
                print(f"fs_handle_cleanup {kind}: SKIP (strace not installed)")
                continue
            # The initial descriptor count uses two getdents64 calls, one
            # for the entries and one for EOF. Fail the next enumeration.
            errno = "EINTR" if kind == "iteration-interrupted" else "EIO"
            command = [strace, "-qq", "-o", os.devnull, "-e", "trace=getdents64",
                       "-e", f"inject=getdents64:error={errno}:when=3", *command]
        try:
            result = subprocess.run(command, capture_output=True, timeout=120, preexec_fn=setup)
        except subprocess.TimeoutExpired:
            failures.append(f"{kind}: timed out")
            continue
        if (result.returncode, result.stdout, result.stderr) != (0, b"hai\nhai\n", b""):
            failures.append(f"{kind}: exit={result.returncode} stdout={result.stdout!r} stderr={result.stderr!r}")
    return failures


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--mio", default=os.environ.get("MIO_CI_MIO", "mio"))
    parser.add_argument("--runs", type=int, default=25)
    parser.add_argument("--bunko-root", default=str(ROOT / "bunko"))
    args = parser.parse_args()
    if not (platform.system() == "Linux" and platform.machine() in ("x86_64", "amd64")):
        print("execution: NOT_RUN (host is %s %s, not Linux x86_64)" % (platform.system(), platform.machine()))
        return 0
    failures = []
    from blocking_io import check as check_blocking_io
    with tempfile.TemporaryDirectory() as work:
        problem = check_descriptor_lease(args.mio, args.bunko_root, Path(work))
        if problem:
            failures.append(f"descriptor_lease: {problem}")
        else:
            print("descriptor_lease: PASS")
        for mode in ([], ["--gc-stress"]):
            image = Path(work) / "blocking-io"
            built = subprocess.run([args.mio, "build", str(HERE / "blocking_io.mio"), "--target=linux-amd64",
                                    "--bunko-root", args.bunko_root, *mode, "-o", str(image)], capture_output=True, timeout=900)
            if built.returncode:
                failures.append(f"blocking_io {mode}: build failed: {(built.stdout + built.stderr)[-500:]!r}")
            else:
                problems = check_blocking_io(image)
                failures.extend(f"blocking_io {mode}: {problem}" for problem in problems)
                if not problems:
                    print(f"blocking_io {mode}: PASS")
            image = Path(work) / "fs-handle-cleanup"
            built = subprocess.run([args.mio, "build", str(HERE / "fs_handle_cleanup.mio"), "--target=linux-amd64",
                                    "--bunko-root", args.bunko_root, *mode, "-o", str(image)], capture_output=True, timeout=900)
            if built.returncode:
                failures.append(f"fs_handle_cleanup {mode}: build failed: {(built.stdout + built.stderr)[-500:]!r}")
            else:
                problems = check_fs_handle_cleanup(image)
                failures.extend(f"fs_handle_cleanup {mode}: {problem}" for problem in problems)
                if not problems:
                    print(f"fs_handle_cleanup {mode}: PASS (available limits)")
        for name, expected in PROGRAMS.items():
            for mode in ("", "--gc-stress"):
                if mode and name in STRESS_SKIPPED:
                    continue
                image = Path(work) / (name + (".stress" if mode else ""))
                command = [args.mio, "build", str(HERE / (name + ".mio")), "--target=linux-amd64", "--bunko-root", args.bunko_root, "-o", str(image)]
                if mode:
                    command.insert(3, mode)
                built = subprocess.run(command, capture_output=True, text=True, timeout=900)
                if built.returncode != 0 or not image.is_file():
                    failures.append("%s%s: build failed: %s" % (name, " " + mode if mode else "", (built.stderr or built.stdout)[-400:]))
                    continue
                runs = 3 if name == "reclaim" or name in HEAVY else args.runs
                for index in range(runs):
                    try:
                        result = subprocess.run([str(image)], capture_output=True, timeout=120)
                    except subprocess.TimeoutExpired:
                        failures.append("%s%s run %d: timeout (hang)" % (name, " " + mode if mode else "", index))
                        break
                    if (result.returncode, result.stdout, result.stderr) != (0, expected, b""):
                        failures.append("%s%s run %d: exit=%s stdout=%r stderr=%r want %r" % (
                            name, " " + mode if mode else "", index, result.returncode, result.stdout[:200], result.stderr[:200], expected))
                        break
                else:
                    print("%s%s: PASS (%d runs)" % (name, " " + mode if mode else "", runs))
        for name, (before, signal_number) in FAULTS.items():
            image = Path(work) / name
            built = subprocess.run([args.mio, "build", str(HERE / (name + ".mio")), "--target=linux-amd64", "--bunko-root", args.bunko_root, "-o", str(image)],
                                   capture_output=True, text=True, timeout=900)
            if built.returncode != 0:
                failures.append("%s: build failed: %s" % (name, (built.stderr or built.stdout)[-300:]))
                continue
            for index in range(3):
                try:
                    result = subprocess.run([str(image)], capture_output=True, timeout=60)
                except subprocess.TimeoutExpired:
                    failures.append("%s run %d: timeout (hang)" % (name, index))
                    break
                if result.returncode != -signal_number or result.stdout != before:
                    failures.append("%s run %d: exit=%s stdout=%r, want death by signal %d after %r" % (name, index, result.returncode, result.stdout[:100], signal_number, before))
                    break
            else:
                print("%s: PASS (3 runs, killed by signal %d at the guard page)" % (name, signal_number))
        for name, code in NEGATIVE.items():
            built = subprocess.run([args.mio, "build", str(HERE / (name + ".mio")), "--target=linux-amd64", "--bunko-root", args.bunko_root,
                                    "-o", str(Path(work) / name)], capture_output=True, text=True, timeout=900)
            text = built.stdout + built.stderr
            if built.returncode == 0 or code not in text:
                failures.append("%s: expected a compile error %s, got exit %s: %s" % (name, code, built.returncode, text[-300:]))
            else:
                print("%s: PASS (rejected with %s)" % (name, code))
    if failures:
        for line in failures:
            print("FAIL " + line, file=sys.stderr)
        return 1
    print("execution: PASS (normal and --gc-stress, with exclusions above)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
