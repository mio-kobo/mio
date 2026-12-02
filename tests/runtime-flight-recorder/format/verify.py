"""Compare native format helpers with Python's V1 little-endian layout."""

import argparse
import struct
import subprocess
import tempfile
from pathlib import Path


HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]


def checksum(data):
    state = 2166136261
    for (word,) in struct.iter_unpack("<I", data):
        state = (state * 65599 + word) % (1 << 32)
    return state


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mio", required=True, type=Path)
    mio = parser.parse_args().mio.resolve()
    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp)
        image = work / "witness"
        subprocess.run([mio, "build", HERE / "witness.mio", "--bunko-root", ROOT / "bunko",
                        "-o", image], cwd=ROOT, check=True, timeout=180)
        fields = (513, 2**40 + 7, 257, 17, 0, 123, 0x123456789abcdef)
        body = struct.pack("<7Q", *fields)
        digest = checksum(body)
        (work / "record.bin").write_bytes(body + struct.pack("<Q", digest))
        output = subprocess.check_output([image], cwd=work, timeout=30)
        actual = tuple(map(int, output.splitlines()))
        if actual != (*fields, digest, digest):
            raise ValueError(f"unexpected decoded V1 record: {actual}")
        expected = struct.pack("<8s6Q8s8s16s24s2Q", b"MIOTTD01", 1, 4235456, 129,
                               512, 3, 0, b"darwin", b"arm64", b"2.2.0-dev",
                               b"pure Mio Native AOT", 0, 0)
        if (work / "header.bin").read_bytes() != expected:
            raise ValueError("native V1 header differs from the 128-byte fixture")
        print("V1 header and record match the independent byte vectors")


if __name__ == "__main__":
    main()
