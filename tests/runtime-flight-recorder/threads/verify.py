"""Exercise write ownership, managed pthread lifecycle and GC protocol events on Darwin."""

import argparse
import platform
import shutil
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
from harness import ROOT, build_private_driver, run, trace_streams

DRIVER = HERE.parent / "gc/driver.mio"
REUSE = HERE / "reuse.mio"
CHANNEL = HERE / "channel.mio"
HANDLES = (1, 257, 513, 769)
JOINED = b"".join(f"{handle}\n7\n".encode() for handle in HANDLES)


def capture(builder, source, work, *, stress=False, complete=True, status=0, stdout):
    image = work / "program"
    mode = "workers-stress" if stress else "workers"
    run([builder, ROOT, source, ROOT / "bunko", image, mode], work)
    if run([image], work, status=status, timeout=45) != stdout:
        raise ValueError(f"{source}: unexpected output")
    path = work / "fixture.mttd"
    streams = trace_streams(path.read_bytes(), 129, complete=complete, flags=int(stress))
    path.unlink()
    if any(detail for ring in streams for _, _, kind, _, _, detail in ring if kind not in (12, 13)):
        raise ValueError("scalar event detail was clobbered")
    return streams


def check_gc(streams):
    stopped = set()
    resumed = set()
    for ring in streams:
        current = {}
        for seq, actor, kind, _, epoch, _ in ring:
            # An overwritten prefix can start mid-epoch. After the first
            # retained enter, its exit must identify the same actor and epoch.
            if kind in (10, 15):
                if kind in current:
                    raise ValueError(f"nested transition at {actor}/{seq}")
                current[kind] = epoch
            if kind in (11, 16):
                enter = 10 if kind == 11 else 15
                if enter in current:
                    if current.pop(enter) != epoch:
                        raise ValueError(f"mismatched epoch at {actor}/{seq}")
                    if kind == 16:
                        stopped.add(epoch)
                    else:
                        resumed.add(epoch)
    requests = {r[4] for ring in streams for r in ring if r[2] == 9}
    if not resumed or not (stopped | resumed).issubset(requests):
        raise ValueError("missing park/resume pair or owning safepoint request")
    if not any(epoch + 1 in stopped for epoch in stopped):
        raise ValueError("missing successive complete stopped-world epochs")
    kinds = {r[2] for ring in streams for r in ring}
    if not {3, 4, 9, 15, 16}.issubset(kinds) or sum(bool(ring) for ring in streams) != 2:
        raise ValueError(f"incomplete concurrent GC witness {kinds}")


def failure(work, mio, injected):
    work.mkdir()
    bunko = work / "bunko"
    shutil.copytree(ROOT / "bunko", bunko)
    adapter = bunko / "kiso/runtime/os/darwin/worker.mio"
    text = adapter.read_text()
    if injected:
        # The writer keeps its real pthread_create. Only the managed-worker
        # create operation in this disposable adapter returns Darwin EAGAIN.
        call = "ir.call(f, 109, 7, [0, 4, 1, 2]);"
        replacement = 'ir.invoke_function(f, "test_thread_create", 7, [0, 4, 1, 2]);'
        anchor = "array.push(functions, f);"
        if text.count(anchor) != 1:
            raise ValueError("expected one worker platform function")
        text = text.replace(anchor, anchor + '''
    kaku fixture = ir.function("test_thread_create");
    ir.put(fixture, ir.constant, 4, 0, 0, 35);
    ir.put(fixture, ir.result, 0, 4, 0, 0);
    array.push(functions, fixture);''')
    else:
        call = "worker_stack_bytes = 8388608"
        replacement = "worker_stack_bytes = 1"
    if text.count(call) != 1:
        raise ValueError("expected one unchanged Darwin worker adapter call site")
    adapter.write_text(text.replace(call, replacement))
    builder = build_private_driver(mio, DRIVER, work, bunko)
    rings = capture(builder, REUSE, work, status=41, complete=False, stdout=b"")
    if not rings[0] or rings[0][0][2] != 1 or any(rings[1:]) or any(r[2] == 2 for r in rings[0]):
        raise ValueError("failed start published a worker or reached normal exit")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mio", required=True, type=Path)
    parser.add_argument("--baseline", type=Path)
    args = parser.parse_args()
    if (platform.system(), platform.machine()) != ("Darwin", "arm64"):
        parser.error("Darwin ARM64 host required")
    mio = args.mio.resolve()
    with tempfile.TemporaryDirectory(prefix="mio-thread-trace-") as tmp:
        work = Path(tmp)
        if args.baseline:
            for source, expected in ((REUSE, JOINED), (CHANNEL, b"17\n")):
                images = []
                for compiler, name in ((args.baseline.resolve(), "base"), (mio, "candidate")):
                    image = work / name
                    run([compiler, "build", source, "--bunko-root", ROOT / "bunko", "-o", image], ROOT)
                    images.append(image.read_bytes())
                if images[0] != images[1] or run([image], work) != expected:
                    raise ValueError(f"ordinary {source.name} changed")
        builder = build_private_driver(mio, DRIVER, work)
        rings = capture(builder, REUSE, work, stdout=JOINED)
        lives = [(r[1], r[2]) for r in rings[1] if r[2] in (17, 18)]
        if lives != [(actor, kind) for actor in HANDLES for kind in (17, 18)] or any(rings[2:]):
            raise ValueError(f"incorrect slot generations or lifetimes {lives}")
        chan = capture(builder, CHANNEL, work, stdout=b"17\n")
        if not any(r[2:5] == (21, 1, 0) for r in chan[1]) or not any(r[2:5] == (22, 1, 0) for r in chan[0]):
            raise ValueError("missing wait/wake requests for the fixture control word")
        # Channel destruction broadcasts to both sequence words of block 2.
        if not {(22, 2, 5), (22, 2, 6)}.issubset({r[2:5] for r in chan[0]}):
            raise ValueError("channel broadcasts did not reach its sequence words")
        locks = [r[2] for ring in chan for r in ring if r[2] in (24, 25)]
        if not locks or locks != [24, 25] * (len(locks) // 2):
            raise ValueError("missing or unbalanced allocator lock operations")
        check_gc(capture(builder, HERE / "epochs.mio", work, stress=True, stdout=b"35\n"))
        active = capture(builder, HERE / "active.mio", work, complete=False,
                         stdout=b"1\n")
        if active[0][-1][2] != 2 or not any(r and r[-1][2] != 18 for r in active[1:]):
            raise ValueError("expected main exit with a live worker")
        failure(work / "create-error", mio, True)
        failure(work / "attr-error", mio, False)
    print("native worker lifetimes, GC, channel, active shutdown and failed starts verified")


if __name__ == "__main__":
    main()
