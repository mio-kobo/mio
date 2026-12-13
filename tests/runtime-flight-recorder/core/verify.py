"""Run a signed ARM64 test image built with the private Darwin recorder emitter."""

import argparse
import platform
import resource
import shutil
import stat
import struct
import subprocess
import tempfile
from pathlib import Path


HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
ERROR = b"canary I/O error\n"


def run(args, cwd, *, status=0, error=b"", preexec_fn=None):
    result = subprocess.run(args, cwd=cwd, capture_output=True, timeout=180, preexec_fn=preexec_fn)
    if (result.returncode, result.stderr) != (status, error):
        raise RuntimeError(f"{args}: exit {result.returncode}, stderr {result.stderr!r}")
    return result.stdout


def compare_trace(data):
    if len(data) != 32960:
        raise ValueError("incorrect file geometry")

    def checksum(part):
        state = 2166136261
        for word, in struct.iter_unpack("<I", part):
            state = (65599 * state + word) & 0xffffffff
        return state

    magic, version, size, rings, cap, flags, hz = struct.unpack_from("<8s6Q", data)
    if (magic, version, size, rings, cap, flags) != (b"MIOTTD01", 1, len(data), 1, 512, 0) or hz <= 0:
        raise ValueError("unexpected file header")
    digest, seal, head = struct.unpack_from("<QQQ", data, 112)
    if (digest, seal, head) != (checksum(data[:112]), int.from_bytes(b"DONE", "little"), 522):
        raise ValueError("unexpected checksum, seal or committed sequence")
    previous_tick = 0
    for seq in range(head - cap + 1, head + 1):
        offset = 192 + ((seq - 1) % cap) * 64
        actual, tick, actor, kind, value, context, detail, crc = struct.unpack_from("<8Q", data, offset)
        expected = (2, 0, 0, 0) if seq == head else (12, 522 - seq, 110, 117)
        if (actual, actor, kind, value, context, detail) != (seq, 0, *expected):
            raise ValueError(f"incorrect committed record {seq}")
        if crc != checksum(data[offset:offset + 56]) or tick <= 0 or tick < previous_tick:
            raise ValueError(f"invalid timestamp or checksum for record {seq}")
        previous_tick = tick


def ordinary_build(work, mio, baseline):
    source = work / "ordinary.mio"
    source.write_text("chant(42);\n", encoding="utf-8")
    for compiler, name in [(mio, "candidate"), (baseline, "base")]:
        image = work / name
        run([compiler, "build", source, "--bunko-root", ROOT / "bunko", "-o", image], work)
        if run([image], work) != b"42\n":
            raise ValueError("ordinary program output changed")
    if (work / "candidate").read_bytes() != (work / "base").read_bytes():
        raise ValueError("disabled recorder changed the ordinary image")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mio", type=Path, required=True)
    parser.add_argument("--baseline", type=Path)
    args = parser.parse_args()
    if (platform.system(), platform.machine()) != ("Darwin", "arm64"):
        parser.error("Darwin ARM64 host required")
    with tempfile.TemporaryDirectory(prefix="mio-trace-core-") as temp:
        work = Path(temp)
        mio = args.mio.resolve()
        if args.baseline:
            ordinary_build(work, mio, args.baseline.resolve())
        package = work / "emitter"
        package.mkdir()
        for source in (ROOT / "bunko/kiso/aot/lower").glob("*.mio"):
            if not source.name.endswith("_test.mio"):
                shutil.copyfile(source, package / source.name)
        shutil.copyfile(HERE / "driver.mio", package / "main.mio")
        builder = work / "builder"
        run([mio, "build", package, "--bunko-root", ROOT / "bunko", "-o", builder], work)
        trace = work / "canary.mttd"
        image = work / "canary"
        run([builder, image, "capture"], work)
        run(["codesign", "--verify", "--strict", image], work)
        # Leaf publication golden: STR X16,[X14,#56]; STLR X17,[X15]; RET.
        # The release-store follows the checksum write in actual linked code.
        publish = struct.pack("<3I", 0xf9001dd0, 0xc89ffdf1, 0xd65f03c0)
        if image.read_bytes().count(publish) != 1:
            raise ValueError("native publication sequence changed")
        run([image], work)
        if stat.S_IMODE(trace.stat().st_mode) != 0o600:
            raise ValueError("incorrect trace permissions")
        prior = trace.read_bytes()
        compare_trace(prior)
        run([image], work, status=74, error=ERROR)
        if trace.read_bytes() != prior:
            raise ValueError("exclusive create modified the existing trace")
        trace.unlink()
        trace.symlink_to(image)
        run([image], work, status=74, error=ERROR)
        trace.unlink()
        run([image], work, status=74, error=ERROR,
            preexec_fn=lambda: resource.setrlimit(resource.RLIMIT_MEMLOCK, (0, 0)))
        if trace.exists() and any(trace.read_bytes()):
            raise ValueError("mlock failure published trace bytes")
        trace.unlink(missing_ok=True)
        anonymous = work / "anonymous"
        run([builder, anonymous, "anonymous"], work)
        run(["codesign", "--verify", "--strict", anonymous], work)
        compare_trace(run([anonymous], work))
        if trace.exists() or b"_pthread_create" in anonymous.read_bytes():
            raise ValueError("anonymous capture acquired file or writer dependencies")
        bad = work / "writer-error"
        run([builder, bad, "writer-error"], work)
        run([bad], work, status=74, error=ERROR)
        if struct.unpack_from("<QQ", trace.read_bytes(), 120) != (0, 522):
            raise ValueError("failed writer must leave the committed ring unsealed")
    print("ARM64 register and stack canaries, wrapped records, and I/O failures verified")


if __name__ == "__main__":
    main()
