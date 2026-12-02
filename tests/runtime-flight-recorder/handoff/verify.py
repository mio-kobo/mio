"""Exercise the recorded gc_park_locked function across a controlled collector handoff."""
import argparse
from pathlib import Path
import platform
import struct
import sys
import tempfile

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
from harness import ROOT, run


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mio", type=Path, required=True)
    args = parser.parse_args()
    if (platform.system(), platform.machine()) != ("Darwin", "arm64"):
        parser.error("requires native Darwin ARM64")
    with tempfile.TemporaryDirectory(prefix="mio-park-handoff-") as temp:
        work = Path(temp)
        builder, image = work / "builder", work / "handoff"
        run([args.mio.resolve(), "build", HERE / "handoff.mio", "--bunko-root", ROOT / "bunko",
             "-o", builder], ROOT, timeout=120)
        run([builder, image], work, timeout=15)
        run(["codesign", "--verify", "--strict", image], work, timeout=10)
        raw = run([image], work, timeout=5)
        if len(raw) != 64:
            raise ValueError(f"expected four 16-byte observations, got {len(raw)} bytes")
        events = list(struct.iter_unpack("<QQ", raw))
        if events != [(10, 8), (11, 8), (10, 8), (11, 8)]:
            raise ValueError(f"unexpected safepoint observations {events}")
    print("Two native safepoint enter/exit pairs named epoch 8 during a controlled owner handoff")


if __name__ == "__main__":
    main()
