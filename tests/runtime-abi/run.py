#!/usr/bin/env python3
"""Runtime ABI contract tests (RA-1, docs/runtime-abi.md) for one native target.

Every case in tests/runtime-abi/cases/*.mio is built by a native Mio CLI (`mio build --target=<target>`), executed on
the host and its stdout compared byte for byte with cases/<name>.expected. Each case also checks its own invariants
and ends with "<name>: ok", so an expected file can never encode a failure. Modes:

  normal      the target's default collector configuration
  gc-stress   `mio build --gc-stress` (collection at (almost) every allocation / tiny threshold)

`--reference <refvm>` additionally runs every case in the Go reference VM (tests/windows-amd64/refvm, which prints only
the program's output, unlike the REPL-style `mio run`) and requires the same transcript:
that is the VM / Native differential and is recorded separately (engine "reference").

Results (PASS / FAIL / NOT_RUN per case and mode) go to <output>/results.json. A runnable fixture passes after its
build, execution and output comparison. Compile-error fixtures compare diagnostics before execution.
`--build-only` records runnable fixtures as NOT_RUN after a successful cross-build.
Python only builds paths, starts processes and compares bytes; it generates no code.
"""
import argparse
import concurrent.futures
import hashlib
import json
import os
import platform
import subprocess
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
SUITES = {"contract": HERE / "cases", "differential": ROOT / "tests" / "native-differential" / "cases"}
# Programs whose run time is quadratic under per-allocation collection (Darwin --gc-stress): default mode only, as in
# the former Go harness (TestLinuxAMD64PureMioLoweringUnderGCStress). Reported NOT_APPLICABLE, never PASS.
STRESS_EXCLUDED = {"differential": {"gc_garbage", "gc_keeps_live_data"}}
TARGETS = ("darwin-arm64", "darwin-amd64", "linux-amd64", "linux-arm64", "windows-amd64", "windows-arm64")


def sha256(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def host_target():
    system, machine = platform.system(), platform.machine().lower()
    if system == "Darwin" and machine in ("arm64", "aarch64"):
        return "darwin-arm64"
    if system == "Darwin" and machine in ("x86_64", "amd64"):
        return "darwin-amd64"
    if system == "Linux" and machine in ("x86_64", "amd64"):
        return "linux-amd64"
    if system == "Linux" and machine in ("aarch64", "arm64"):
        return "linux-arm64"
    if system == "Windows" and machine in ("amd64", "x86_64"):
        return "windows-amd64"
    if system == "Windows" and machine in ("arm64", "aarch64"):
        return "windows-arm64"
    return "%s-%s" % (system.lower(), machine)


def run(argv, timeout, cwd=None, env=None):
    started = time.monotonic()
    try:
        proc = subprocess.run(argv, cwd=cwd, env=env, capture_output=True, timeout=timeout)
        return proc.returncode, proc.stdout, proc.stderr, time.monotonic() - started, False
    except subprocess.TimeoutExpired as error:
        return None, error.stdout or b"", error.stderr or b"", time.monotonic() - started, True


def rejection_error(code, stderr, expected):
    if code != 1:
        return "expected a compile error (exit 1), got %s" % code
    try:
        diagnostic = json.loads(stderr.splitlines()[0])
        span = next(label["span"] for label in diagnostic["labels"] if label["primary"])
        location = span["start"]
        actual = [diagnostic["code"], location["line"], location["column"]]
    except (IndexError, KeyError, StopIteration, ValueError, TypeError):
        return "missing structured diagnostic: %s" % stderr.decode(errors="replace").strip()[:300]
    return "" if actual == expected else "expected %s, got %s" % (expected, actual)


def resolve_jobs():
    default = max(1, min(os.cpu_count() or 1, 3))
    raw = os.environ.get("MIO_RUNTIME_ABI_JOBS", "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        sys.exit("invalid MIO_RUNTIME_ABI_JOBS: %r" % raw)
    if value < 1:
        sys.exit("MIO_RUNTIME_ABI_JOBS must be >= 1, got %d" % value)
    return value


def run_case(task):
    name = task["name"]
    source = Path(task["source"])
    output = Path(task["output"])
    work_root = Path(task["work_root"])
    mio = Path(task["mio"])
    target = task["target"]
    suite = task["suite"]
    modes = task["modes"]
    suffix = task["suffix"]
    execute = task["execute"]
    host = task["host"]
    reference = task["reference"]
    timeout = task["timeout"]
    env = dict(os.environ, MIO_BUNKO=str(ROOT / "bunko"))
    items = []

    def add(mode, engine, status, reason="", **extra):
        item = dict(case=name, mode=mode, engine=engine, target=target, status=status, reason=reason)
        item.update(extra)
        items.append(item)

    if source.parent.name == "compile-errors":
        try:
            expected_diagnostic = json.loads(source.with_suffix(".diagnostic").read_text())
        except (OSError, ValueError) as error:
            add("-", "contract", "FAIL", "missing or invalid diagnostic fixture: %s" % error)
            return items
        for mode in modes:
            image = output / ("%s-%s%s" % (name, mode, suffix))
            argv = [mio, "build", source.relative_to(ROOT), "--target=" + target, "--format=json", "-o", image]
            if mode == "gc-stress":
                argv.append("--gc-stress")
            code, out, err, _, timed_out = run(argv, timeout, cwd=ROOT, env=env)
            (output / ("%s-%s.build.log" % (name, mode))).write_bytes(out + err)
            why = "build timed out" if timed_out else rejection_error(code, err, expected_diagnostic)
            if why:
                add(mode, "native", "FAIL", why)
            elif not execute:
                add(mode, "native", "NOT_RUN", "cross-build rejected with the expected diagnostic")
            else:
                add(mode, "native", "PASS")
        if reference:
            argv = [reference, ROOT / "bunko", "check", source]
            code, out, err, _, timed_out = run(argv, timeout, cwd=ROOT, env=env)
            (output / ("%s-reference.stderr" % name)).write_bytes(out + err)
            why = "reference check timed out" if timed_out else rejection_error(code, err, expected_diagnostic)
            add("check", "reference", "FAIL" if why else "PASS", why)
        return items

    expected_path = source.with_suffix(".expected")
    expected = expected_path.read_bytes() if expected_path.exists() else None
    # contract cases must succeed and end with "<name>: ok"; differential cases may end in a runtime error, whose
    # exit class (0 or nonzero, from the reference VM) is in <name>.exit
    exit_path = source.with_suffix(".exit")
    want_success = suite == "contract" or (exit_path.exists() and exit_path.read_text().strip() == "0")
    if expected is None or (suite == "contract" and not expected.endswith((name + ": ok\n").encode())) or \
            (suite != "contract" and not exit_path.exists()):
        add("-", "contract", "FAIL", "missing expected transcript / exit class (contract cases must end with '%s: ok')" % name)
        return items

    with tempfile.TemporaryDirectory(prefix=name + "-", dir=work_root) as case_tmp:
        case_env = dict(os.environ, TMPDIR=case_tmp, TEMP=case_tmp, TMP=case_tmp)
        for mode in modes:
            if mode == "gc-stress" and name in STRESS_EXCLUDED.get(suite, ()):
                add(mode, "native", "NOT_APPLICABLE", "excluded from gc-stress: quadratic under per-allocation collection")
                continue
            image = output / ("%s-%s%s" % (name, mode, suffix))
            argv = [str(mio), "build", str(source.relative_to(ROOT)), "--target=" + target, "-o", str(image)]
            if mode == "gc-stress":
                argv.append("--gc-stress")
            code, out, err, seconds, timed_out = run(argv, timeout, cwd=ROOT, env=env)
            (output / ("%s-%s.build.log" % (name, mode))).write_bytes(out + err)
            if timed_out or code != 0 or not image.exists():
                add(mode, "native", "FAIL", "build failed (exit %s): %s" % (code, err.decode(errors="replace").strip()[:300]),
                    build_seconds=round(seconds, 3))
                continue
            built = dict(image_sha256=sha256(image), build_seconds=round(seconds, 3))
            if not execute:
                add(mode, "native", "NOT_RUN", "built only: %s images cannot run on %s" % (target, host), **built)
                continue
            code, out, err, seconds, timed_out = run([str(image)], timeout, cwd=case_tmp, env=case_env)
            (output / ("%s-%s.stdout" % (name, mode))).write_bytes(out)
            (output / ("%s-%s.stderr" % (name, mode))).write_bytes(err)
            built.update(run_seconds=round(seconds, 3), exit_code=code)
            if timed_out:
                add(mode, "native", "FAIL", "timed out after %ss" % timeout, **built)
            elif (code == 0) != want_success:
                add(mode, "native", "FAIL", "exit %s (expected %s): %s" % (code, "0" if want_success else "nonzero",
                    err.decode(errors="replace").strip()[:300]), **built)
            elif out != expected:
                add(mode, "native", "FAIL", "stdout differs from %s" % expected_path.name, **built)
            else:
                add(mode, "native", "PASS", **built)
        if reference:
            code, out, err, seconds, timed_out = run([reference, str(ROOT / "bunko"), "run", str(source)], timeout, cwd=ROOT, env=env)
            (output / ("%s-reference.stdout" % name)).write_bytes(out)
            (output / ("%s-reference.stderr" % name)).write_bytes(err)
            if timed_out or (code == 0) != want_success:
                add("vm", "reference", "FAIL", "reference VM exit %s: %s" % (code, err.decode(errors="replace").strip()[:300]))
            elif out != expected:
                add("vm", "reference", "FAIL", "reference VM stdout differs from %s" % expected_path.name)
            else:
                add("vm", "reference", "PASS", run_seconds=round(seconds, 3))
    return items


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--mio", required=True, help="native Mio CLI that builds the cases")
    parser.add_argument("--target", required=True, choices=TARGETS)
    parser.add_argument("--suite", default="contract", choices=sorted(SUITES))
    parser.add_argument("--output", required=True)
    parser.add_argument("--modes", default="normal,gc-stress")
    parser.add_argument("--cases", default="", help="comma separated subset (default: all)")
    parser.add_argument("--build-only", action="store_true", help="build, never execute (cross-target images)")
    parser.add_argument("--reference", default="", help="Go reference VM host (go build ./tests/windows-amd64/refvm) for the VM differential")
    parser.add_argument("--timeout", type=int, default=600)
    args = parser.parse_args()

    modes = [m for m in args.modes.split(",") if m]
    for mode in modes:
        if mode not in ("normal", "gc-stress"):
            sys.exit("unknown mode " + mode)
    output = Path(args.output).resolve()
    output.mkdir(parents=True, exist_ok=True)
    mio = Path(args.mio).resolve()
    cases = SUITES[args.suite]
    sources = {p.stem: p for p in cases.glob("*.mio")}
    if args.suite == "differential":
        sources.update((p.stem, p) for p in (cases / "compile-errors").glob("*.mio"))
    names = sorted(sources)
    if args.cases:
        wanted = args.cases.split(",")
        missing = [n for n in wanted if n not in names]
        if missing:
            sys.exit("unknown cases: %s" % ", ".join(missing))
        names = wanted
    host = host_target()
    execute = not args.build_only
    if execute and host != args.target:
        sys.exit("host %s cannot execute %s images; use --build-only" % (host, args.target))
    suffix = ".exe" if args.target in ("windows-amd64", "windows-arm64") else ""
    jobs = resolve_jobs()
    results = []

    with tempfile.TemporaryDirectory(prefix="runtime-abi-work-") as work_root:
        tasks = [
            dict(name=name, source=str(sources[name]), output=str(output), work_root=work_root,
                 mio=str(mio), target=args.target, suite=args.suite, modes=modes, suffix=suffix,
                 execute=execute, host=host, reference=args.reference, timeout=args.timeout)
            for name in names
        ]
        if jobs == 1 or len(tasks) <= 1:
            case_batches = [run_case(task) for task in tasks]
        else:
            with concurrent.futures.ProcessPoolExecutor(max_workers=min(jobs, len(tasks))) as pool:
                case_batches = list(pool.map(run_case, tasks))
        for batch in case_batches:
            for item in batch:
                results.append(item)
                print("%-8s %-18s %-10s %-9s %s" % (item["status"], item["case"], item["mode"], item["engine"], item["reason"]), flush=True)

    summary = {}
    for item in results:
        summary[item["status"]] = summary.get(item["status"], 0) + 1
    report = dict(schema_version=1, suite="runtime-abi-" + args.suite, contract="RA-1", target=args.target, host=host,
                  host_platform=platform.platform(), compiler=str(mio), compiler_sha256=sha256(mio),
                  executed=execute, summary=summary, results=results)
    (output / "results.json").write_text(json.dumps(report, indent=2) + "\n")
    print("summary: %s" % json.dumps(summary, sort_keys=True))
    if summary.get("FAIL"):
        return 1
    if not execute:
        return 2  # nothing was executed: never a PASS
    return 0


if __name__ == "__main__":
    sys.exit(main())
