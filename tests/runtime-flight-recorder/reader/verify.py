"""Compare a native trace reader's metadata and every returned file byte with synthetic inputs."""

import argparse
import hashlib
import struct
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
from harness import ROOT, run
from header.verify import header, with_crc


def cases():
    def image(rings):
        size = rings * 32832
        return with_crc(header(rings)) + hashlib.shake_256(b"MTTD reader fixture").digest(size)

    one, many = image(1), image(129)
    yield "one-ring", one, 1, "", ""
    yield "many-rings", many, 129, "", ""
    yield "header-only", one[:128], 1, "", ""
    for size in (65535, 65536, 65537, 128 + 65536 + 17):
        yield f"partial-{size}", many[:size], 129, "", ""
    yield "short-header", one[:127], 0, "trace.truncated_header", "status=incomplete"
    yield "empty", b"", 0, "trace.truncated_header", "status=incomplete"
    yield "extra-byte", one + b"!", 0, "trace.trailing_bytes", "status=corrupt"
    yield "oversize", with_crc(one[:16] + b"\xff" * 8 + one[24:128]), 0, "trace.invalid_header", "status=corrupt"
    yield "bad-geometry", with_crc(header(2)), 0, "trace.invalid_header", "status=corrupt"
    yield "missing", None, 0, "trace.open_failed", ""


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mio", required=True, type=Path)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="mio-trace-reader-") as tmp:
        work = Path(tmp)
        exe = work / "witness"
        run([args.mio.resolve(), "build", HERE / "witness.mio", "--bunko-root", ROOT / "bunko", "-o", exe], ROOT)
        corpus, results = hashlib.sha256(), hashlib.sha256()
        for count, (name, data, rings, key, status) in enumerate(cases(), 1):
            path, output = work / name, work / (name + ".out")
            if data is not None:
                path.write_bytes(data)
            prefix = name.encode() + b"\0"
            corpus.update(prefix + struct.pack("<q", -1 if data is None else len(data)) + (data or b""))
            seen = run([exe, path, output], work, timeout=30)
            if rings:
                total = 128 + 32832 * rings
                want = [key, status, str(len(data)), str(total), str(rings), str(total)]
                returned = output.read_bytes()
                if len(returned) != total or returned[:len(data)] != data:
                    raise ValueError(f"{name}: input bytes or buffer length differ")
                results.update(hashlib.sha256(returned[:len(data)]).digest())
            else:
                want = [key, status, "0", "0", "absent"]
                if output.exists():
                    raise ValueError(f"{name}: reader supplied an untrusted image")
            if seen != ("\n".join(want) + "\n").encode():
                raise ValueError(f"{name}: got {seen!r}, expected {want!r}")
            results.update(prefix + seen)
        print(f"cases={count} corpus_sha256={corpus.hexdigest()} output_sha256={results.hexdigest()}")


if __name__ == "__main__":
    main()
