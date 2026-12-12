"""Build recordings through the public pipeline and exercise their Darwin executable images."""

import argparse
import hashlib
import json
from pathlib import Path
import platform
import re
import resource
import stat
import struct
import subprocess
import sys
import tempfile

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
from harness import ROOT, run, trace_streams

WORKER = HERE.parent / "threads/reuse.mio"
JOINED = b"1\n7\n257\n7\n513\n7\n769\n7\n"


def require(ok, message):
    if not ok:
        raise ValueError(message)


def signed_pages(image):
    data = image.read_bytes()
    magic, arch, _, kind, commands, load_bytes = struct.unpack_from("<6I", data)
    require((magic, arch, kind) == (0xfeedfacf, 0x100000c, 2), "expected ARM64 Mach-O executable")
    offsets = []
    at = 32
    for _ in range(commands):
        cmd, size = struct.unpack_from("<II", data, at)
        require(8 <= size <= 32 + load_bytes - at, "invalid load command")
        if cmd == 29:
            offsets.append(struct.unpack_from("<II", data, at + 8))
        at += size
    require(at == 32 + load_bytes and len(offsets) == 1, "missing LC_CODE_SIGNATURE")
    start, size = offsets[0]
    require(start + size == len(data), "signature range")
    magic, length, count, slot, directory = struct.unpack_from(">5I", data, start)
    require(magic == 0xfade0cc0 and length <= size and (count, slot) == (1, 0), "invalid signature container")
    cd = start + directory
    magic, length_cd, _, flags, hashes, _, special, pages, limit = struct.unpack_from(">9I", data, cd)
    require(magic == 0xfade0c02 and flags & 2 and special == 0 and limit == start and
            cd + length_cd <= start + length and pages == (limit + 4095) // 4096 and
            hashes + pages * 32 <= length_cd and data[cd+36:cd+40] == bytes((32, 2, 0, 12)),
            "invalid ad-hoc SHA-256 CodeDirectory")
    for page in range(pages):
        expected = hashlib.sha256(data[page*4096:min((page+1)*4096, limit)]).digest()
        require(data[cd+hashes+32*page:cd+hashes+32*(page+1)] == expected, "code slot hash differs")
    return hashlib.sha256(data).hexdigest()


def verify_rebuild(mio, work, bunko):
    source, image = work / "rebuild.mio", work / "rebuild"
    command = [mio, "build", source, "--bunko-root", bunko, "-o", image]
    source.write_text("chant(17);\n")
    run(command, ROOT)
    require(run([image], work) == b"17\n", "first executable")
    with image.open("rb") as previous:
        old_bytes = previous.read()
        old_inode = image.stat().st_ino
        source.write_text("chant(83);\n")
        capture = work / "replacement.mttd"
        run(command + ["--record=" + str(capture)], ROOT)
        require(image.stat().st_ino != old_inode, "reused executed inode")
        previous.seek(0)
        require(previous.read() == old_bytes, "changed previously published bytes")
        signed_pages(image)
        require(run([image], work) == b"83\n", "replacement executable")
        trace_streams(capture.read_bytes(), 1)
    published = image.stat().st_ino, image.read_bytes()
    source.write_text("chant(\n")
    result = subprocess.run(command, cwd=ROOT, capture_output=True, timeout=60)
    require(result.returncode == 1, "invalid rebuild succeeded")
    require((image.stat().st_ino, image.read_bytes()) == published, "failed rebuild changed executable")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mio", required=True, type=Path)
    parser.add_argument("--baseline", type=Path, help="direct parent's native CLI for ordinary image comparison")
    parser.add_argument("--cross", action="store_true", help="verify generated Darwin format and signatures on Linux x64")
    args = parser.parse_args()
    host = (platform.system(), platform.machine())
    require(host == (("Linux", "x86_64") if args.cross else ("Darwin", "arm64")), "wrong test host")
    mio = args.mio.resolve()
    bunko = ROOT / "bunko"
    messages = json.loads((ROOT / "selfhost/i18n/locales/zh-CN.json").read_text())["messages"]
    init_error = ("E_TRACE " + messages["trace.init_failed"] + "\n").encode()
    with tempfile.TemporaryDirectory(prefix="mio-recorded-build-") as tmp:
        work = Path(tmp)
        builder = work / "builder"
        run([mio, "build", HERE / "witness.mio", "--bunko-root", bunko, "-o", builder], ROOT)
        scalar = work / "scalar.mio"
        scalar.write_text("chant(42);\n")
        if not args.cross:
            verify_rebuild(mio, work, bunko)
        cases = [("single", scalar, b"42\n", "normal"), ("workers", WORKER, JOINED, "normal"),
                 ("observe", HERE.parent / "gc/live.mio", b"125\n", "stress-observed"),
                 ("anonymous", scalar, b"42\n", "normal"), ("anonymous-worker", WORKER, JOINED, "normal")]
        for name, source, expected, profile in cases:
            directory = work / name
            directory.mkdir()
            image = directory / "program"
            path = "" if name.startswith("anonymous") else "run.mttd"
            argv = [builder, ROOT, source, bunko, image, path, profile, "zh-CN"]
            require(run(argv, directory) == b"", "unexpected pipeline diagnostics")
            require(set(directory.iterdir()) == {image}, "building wrote a trace before execution")
            digest = signed_pages(image)
            stored = image.read_bytes()
            for code, key in (("E_TRACE_SEQUENCE_LIMIT", "sequence_limit"), ("E_TRACE_SYNC", "sync_failed")):
                require((code + " " + messages["trace." + key] + "\n").encode() in stored, "missing localized " + code)
            print(f"{name} bytes={image.stat().st_size} sha256={digest}")
            if args.cross:
                continue
            run(["codesign", "--verify", "--strict", image], directory)
            program = subprocess.run([image], cwd=directory, capture_output=True, check=True, timeout=45)
            require(program.stdout == expected, f"{name}: changed program output")
            if name == "observe":
                require(re.search(rb"^mio-gc allocated_objects=[1-9][0-9]*$", program.stderr, re.M),
                        "missing GC observation counters")
            else:
                require(not program.stderr, f"{name}: unexpected diagnostics")
            if not path:
                # A disabled recorder would still run with a zero locked-memory quota.
                require(run([image], directory, status=74, error=init_error,
                            preexec_fn=lambda: resource.setrlimit(resource.RLIMIT_MEMLOCK, (0, 0))) == b"",
                        "memory-only recorder did not enforce initialization")
                require(set(directory.iterdir()) == {image}, "memory-only execution created a file")
                continue
            recorded = directory / path
            data = recorded.read_bytes()
            require(stat.S_IMODE(recorded.stat().st_mode) == 0o600 and data[72:88] == b"api-fixture".ljust(16, b"\0"),
                    "recorder permissions or runtime metadata differ")
            rings = trace_streams(data, 129 if name == "workers" else 1, flags=3 if name == "observe" else 0)
            require(rings[0][0][2] == 1 and rings[0][-1][2] == 2, "missing recorded process lifetime")
            if name == "single":
                require([r[2] for r in rings[0]] == [1, 2], "scalar process lifetime")
                require(run([image], directory, status=74, error=init_error) == b"" and recorded.read_bytes() == data,
                        "exclusive path failure reached user code or changed the recording")
            elif name == "workers":
                lives = [(r[1], r[2]) for r in rings[1] if r[2] in (17, 18)]
                require(lives == [(handle, kind) for handle in (1, 257, 513, 769) for kind in (17, 18)] and
                        not any(rings[2:]), "worker lifetimes or generations differ")
            else:
                require({3, 4, 12, 14}.issubset({r[2] for r in rings[0]}), "GC stress events missing")

        for declaration in ['c "labs"', 'c "fixture.dll" "foreign_abs"']:
            source = work / "ffi.mio"
            image = work / "ffi-image"
            source.write_text(f'waza foreign_abs(v: int64) -> int64 = {declaration};\nchant(foreign_abs(4));\n')
            got = run([builder, ROOT, source, bunko, image, "ffi.mttd", "normal", "zh-CN"], work, status=65)
            require(got == ("E_TRACE " + messages["trace.unsupported_c_abi"] + "\n").encode() and
                    not image.exists() and not (work / "ffi.mttd").exists(), "FFI recording gate failed")
        if args.baseline:
            for source, expected in [(scalar, b"42\n"), (WORKER, JOINED)]:
                images = []
                for compiler in [args.baseline.resolve(), mio]:
                    image = work / "ordinary"
                    run([compiler, "build", source, "--bunko-root", bunko, "-o", image], ROOT)
                    images.append(image.read_bytes())
                    require(run([image], work) == expected, "ordinary output differs")
                require(images[0] == images[1], "ordinary artifact differs from parent CLI")
    result = "cross-built Darwin images, verified code slots" if args.cross else "executed signed Darwin recordings"
    print(f"{result}; five profiles and two C ABI rejections passed")


if __name__ == "__main__":
    main()
