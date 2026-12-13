"""Verify real collector phases and allocator decisions in a recorded Darwin program."""

import argparse
import platform
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
from harness import ROOT, build_private_driver, run, single_ring


def check_cycles(rows):
    phase_kinds = (3, 5, 6, 7, 8, 14, 4)
    phases = [row for row in rows if row[1] in phase_kinds]
    collectors = set()
    reclaimed = []
    for at in range(0, len(phases), len(phase_kinds)):
        cycle = phases[at:at + len(phase_kinds)]
        if tuple(row[1] for row in cycle) != phase_kinds or any(row[3] != cycle[0][0] for row in cycle):
            raise ValueError(f"unexpected collector phases or context {cycle}")
        collectors.add(cycle[0][2])
        reclaimed.append(cycle[-2][2])
    if collectors != {1, 2} or not any(reclaimed):
        raise ValueError("expected minor and major collections and a nonzero reclaim")


def ordinary(mio, baseline, work):
    for name in ("cross_generation", "large_objects"):
        case = ROOT / "tests/runtime-abi/cases" / name
        images = []
        for compiler, suffix in ((baseline, "base"), (mio, "candidate")):
            image = work / f"{name}-{suffix}"
            run([compiler, "build", case.with_suffix(".mio"), "--bunko-root", ROOT / "bunko", "-o", image], work)
            images.append(image.read_bytes())
        if images[0] != images[1]:
            raise ValueError(f"ordinary {name} executable changed")
        if run([image], work) != case.with_suffix(".expected").read_bytes():
            raise ValueError(f"ordinary {name} output changed")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mio", type=Path, required=True)
    parser.add_argument("--baseline", type=Path)
    args = parser.parse_args()
    if (platform.system(), platform.machine()) != ("Darwin", "arm64"):
        parser.error("Darwin ARM64 host required")
    mio = args.mio.resolve()
    with tempfile.TemporaryDirectory(prefix="mio-gc-trace-") as tmp:
        work = Path(tmp)
        if args.baseline:
            ordinary(mio, args.baseline.resolve(), work)
        builder = build_private_driver(mio, HERE / "driver.mio", work)
        image = work / "program"
        trace = work / "fixture.mttd"

        def build(source, mode, status=0):
            return run([builder, ROOT, source, ROOT / "bunko", image, mode], work, status=status)

        source = HERE / "live.mio"
        for mode in ("normal", "stress"):
            build(source, mode)
            if run([image], work) != b"125\n":
                raise ValueError("recording changed the live array or arithmetic")
            rows = single_ring(trace.read_bytes(), flags=int(mode == "stress"))
            trace.unlink()
            if rows[0][:2] != (1, 1) or rows[-1][1] != 2:
                raise ValueError("expected an intact process lifetime")
            if not any(row[1:3] == (23, 163840) for row in rows):
                raise ValueError("missing page-rounded LOS mapping")
            if not any(row[1:] == (12, 160032, 0, 102) for row in rows):
                raise ValueError("missing registered backing-store allocation")
            if mode == "stress":
                check_cycles(rows)
        for count in (262144, 200000000):
            failed = work / "allocation.mio"
            failed.write_text(f'yobu "kiso/array";\nkaku a = array.make[int64]({count}, 0);\nchant(len(a));\n')
            build(failed, "normal")
            if run([image], work, status=2):
                raise ValueError("failed allocation returned to user code")
            rows = single_ring(trace.read_bytes(), complete=False)
            trace.unlink()
            if count == 262144:
                if rows[-2][1:] != (13, 32 + count * 8, 0, 102) or rows[-1][1] != 26:
                    raise ValueError(f"missing terminal allocator decision {rows[-2:]}")
            elif [row[1] for row in rows] != [1, 26]:
                raise ValueError("oversize preflight reached the allocator")
        image.unlink()
        for case, mode, expected in [(source, "old-proto", b"5001\n"),
                                     (ROOT / "tests/threads/basic.mio", "normal", b"11\n")]:
            if build(case, mode, 67) != expected or image.exists() or trace.exists():
                raise ValueError("unsupported profile or worker did not fail closed")
    print("native GC cycles, allocator outcomes and recording exclusions verified")


if __name__ == "__main__":
    main()
