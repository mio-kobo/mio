"""Verify V1 header-only decode and localized diagnostics against fixed byte vectors."""

import argparse
import hashlib
import json
import struct
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
from format.verify import checksum
from harness import ROOT, run

DONE = int.from_bytes(b"DONE", "little")
CORPUS_SHA256 = "a2b69a64f44ab1403210660d7d7b63bf54bbe94ce7eb6c1b9d7e92dc9267ff2a"
KEYS = ["", "trace.truncated_header", "trace.invalid_magic", "trace.unknown_version", "trace.invalid_header"]
STATUS = ["", "status=incomplete", "status=corrupt", "", "status=corrupt"]


def header(rings=1, flags=1, seal=DONE):
    return struct.pack("<8s6Q8s8s16s24s2Q", b"MIOTTD01", 1, 128 + 32832 * rings, rings,
                       512, flags, 24000000, b"darwin", b"arm64", b"2.2.0-dev",
                       b"pure Mio Native AOT", 0, seal)


def with_crc(data):
    return data[:112] + struct.pack("<Q", checksum(data[:112])) + data[120:]


def cases():
    complete = with_crc(header())
    yield "complete", complete, 128, 0
    yield "unsealed-workers", with_crc(header(129, 3, 0)), 128, 0
    yield "extra-ring-byte", complete + b"\0", 129, 0
    yield "empty", b"", 0, 1
    yield "one-byte-short", complete[:127], 127, 1
    yield "partial-read", complete, 100, 1
    yield "negative-read", complete, -1, 4
    yield "overreported-read", complete, 129, 4
    yield "invalid-seal", with_crc(header(seal=1)), 128, 4
    yield "bad-crc", complete[:112] + bytes(8) + complete[120:], 128, 4
    for name, offset, replacement, error in [
        ("magic", 0, b"MIOTTD02", 2), ("version", 8, struct.pack("<Q", 2), 3),
        ("size", 16, struct.pack("<Q", 32959), 4), ("signed-size", 16, b"\xff" * 8, 4),
        ("two-rings", 24, struct.pack("<Q", 2), 4), ("overflow-rings", 24, b"\xff" * 8, 4),
        ("capacity", 32, struct.pack("<Q", 511), 4), ("flags", 40, struct.pack("<Q", 4), 4),
        ("zero-clock", 48, bytes(8), 4), ("signed-clock", 48, b"\xff" * 8, 4),
        ("wrong-os", 56, b"linux\0\0\0", 4), ("arch-padding", 70, b"X", 4),
        ("runtime-padding", 86, b"X", 4), ("build-control", 88, b"\n", 4),
    ]:
        data = bytearray(complete)
        data[offset:offset + len(replacement)] = replacement
        yield name, with_crc(bytes(data)), 128, error


def expected(data, error, locales):
    key = KEYS[error]
    lines = [str(error), key, STATUS[error]]
    if key:
        messages = [locale[key] for locale in locales]
        if not all(messages) or messages[0] == messages[1]:
            raise ValueError(f"missing distinct English and Japanese translations for {key}")
        lines.extend([*messages, "absent"])
    else:
        _, size, rings, _, flags, hz = struct.unpack_from("<6Q", data, 8)
        sealed = struct.unpack_from("<Q", data, 120)[0] == DONE
        lines.extend(map(str, [size, rings, flags, hz, "2.2.0-dev", "pure Mio Native AOT", "hai" if sealed else "iie"]))
    return ("\n".join(lines) + "\n").encode()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mio", required=True, type=Path)
    parser.add_argument("--fixtures", type=Path, help="generate into an empty directory or verify an existing corpus")
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="mio-ttd-headers-") as tmp:
        work = Path(tmp)
        fixtures = (args.fixtures or work / "inputs").resolve()
        fixtures.mkdir(exist_ok=True)
        vectors = sorted(cases())
        existing = {p.name for p in fixtures.iterdir()}
        names = {name + ".bin" for name, *_ in vectors}
        if existing and existing != names:
            raise ValueError("existing fixture directory differs from the V1 corpus")
        image = work / "reader"
        run([args.mio.resolve(), "build", HERE / "witness.mio", "--bunko-root", ROOT / "bunko", "-o", image], ROOT)
        locales = [json.loads((ROOT / f"selfhost/i18n/locales/{lang}.json").read_text())["messages"]
                   for lang in ("en-US", "ja-JP")]
        corpus, results = hashlib.sha256(), hashlib.sha256()
        for name, data, available, error in vectors:
            path = fixtures / (name + ".bin")
            if not existing:
                with path.open("xb") as out:
                    out.write(data)
            if path.is_symlink() or path.read_bytes() != data:
                raise ValueError(f"fixture differs: {name}")
            actual = run([image, path, str(available)], work, timeout=5)
            want = expected(data, error, locales)
            if actual != want:
                raise ValueError(f"{name}: got {actual!r}, expected {want!r}")
            corpus.update(name.encode() + b"\0" + struct.pack("<qI", available, len(data)) + data)
            results.update(name.encode() + b"\0" + actual)
        if corpus.hexdigest() != CORPUS_SHA256:
            raise ValueError("V1 golden corpus digest changed")
        print(f"cases={len(vectors)} corpus_sha256={corpus.hexdigest()} output_sha256={results.hexdigest()}")


if __name__ == "__main__":
    main()
