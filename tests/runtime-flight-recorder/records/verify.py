"""Verify V1 retained windows from native filesystem input against independent byte fixtures."""

import argparse
import hashlib
import struct
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
from format.verify import checksum
from harness import ROOT, run
from header.verify import DONE, header, with_crc

CAPACITY = 512
RING = 64 + 64 * CAPACITY
MAX_SEQ = 2**52 - 1


def offset(slot, seq):
    return 128 + slot * RING + 64 + (seq - 1) % CAPACITY * 64


def write_row(data, slot, seq, row):
    at = offset(slot, seq)
    body = struct.pack("<7Q", *row)
    data[at:at + 64] = body + struct.pack("<Q", checksum(body))


def fixture(head, slot=0, seal=DONE):
    rings = 129 if slot else 1
    data = bytearray(with_crc(header(rings, seal=seal))) + bytearray(RING * rings)
    struct.pack_into("<Q", data, 128 + slot * RING, head)
    actor = 256 + slot if slot else 0
    rows = [(n, 500 + n, actor, 12, 32, n % 17, 8) for n in range(max(1, head - 511), head + 1)]
    for row in rows:
        write_row(data, slot, row[0], row)
    return data, rows


def window(head, rows=(), *, missing=0, invalid=0, absent=False):
    dropped = max(0, head - 512)
    fields = [dropped + 1, head, dropped, missing, invalid, "hai" if absent else "iie", len(rows)]
    return ("\n".join(map(str, fields + [v for row in rows for v in row])) + "\n").encode()


def vectors():
    for head in (0, 1, 512, 513, MAX_SEQ):
        data, rows = fixture(head)
        yield f"head-{head}", 0, data, window(head, rows)
    worker, rows = fixture(2, slot=1)
    yield "worker-generation-one", 1, worker, window(2, rows)
    write_row(worker, 1, 1, (*rows[0][:2], 258, *rows[0][3:]))
    yield "wrong-worker-slot", 1, worker, window(2, rows[1:], invalid=1)
    yield "worker-header-missing", 1, worker[:128 + RING + 63], window(0, absent=True)

    data, rows = fixture(3)
    yield "partial-last-byte", 0, data[:offset(0, 3) + 63], window(3, rows[:2], missing=1)
    yield "only-ring-header", 0, data[:192], window(3, missing=3)
    yield "short-ring-header", 0, data[:191], window(0, absent=True)
    yield "no-ring-header", 0, data[:128], window(0, absent=True)
    yield "negative-slot", -1, data, window(0, invalid=1)
    yield "out-of-range-slot", 1, data, window(0, invalid=1)
    for head in (MAX_SEQ + 1, 2**63):
        bad = data.copy()
        struct.pack_into("<Q", bad, 128, head)
        yield f"invalid-head-{head}", 0, bad, window(0, invalid=1)

    for index, value, name in [(0, 0, "zero-sequence"), (0, 3, "other-sequence"),
                               (1, 499, "clock-regression"), (2, 256, "wrong-main-actor"),
                               (3, 0, "zero-kind"), (3, 27, "unknown-kind")]:
        bad = data.copy()
        altered = list(rows[1])
        altered[index] = value
        write_row(bad, 0, 2, altered)
        yield name, 0, bad, window(3, [rows[0], rows[2]], invalid=1)
    for index in range(8):
        bad = data.copy()
        if index == 7:
            struct.pack_into("<Q", bad, offset(0, 2) + 56, 2**63)
        else:
            altered = list(rows[1])
            altered[index] = 2**63
            write_row(bad, 0, 2, altered)
        yield f"high-bit-word-{index}", 0, bad, window(3, [rows[0], rows[2]], invalid=1)
    bad = data.copy()
    write_row(bad, 0, 2, (2, 9999, *rows[1][2:]))
    bad[offset(0, 2) + 56] ^= 1
    yield "bad-checksum-high-clock", 0, bad, window(3, [rows[0], rows[2]], invalid=1)
    equal = (2, rows[0][1], *rows[1][2:])
    write_row(data, 0, 2, equal)
    yield "equal-ticks", 0, data, window(3, [rows[0], equal, rows[2]])

    for seal in (0, DONE):
        data, rows = fixture(513, seal=seal)
        future = (514, 1014, *rows[0][2:])
        write_row(data, 0, 2, future)
        yield f"overwrite-{seal}", 0, data, window(513, rows[1:], missing=int(not seal), invalid=int(bool(seal)))
        data, rows = fixture(1, seal=seal)
        data[offset(0, 2)] = 1
        data[offset(0, 500) + 63] = 2
        yield f"unused-full-{seal}", 0, data, window(1, rows, invalid=int(bool(seal)))
        yield f"unused-partial-{seal}", 0, data[:-1], window(1, rows)
    data, rows = fixture(513)
    yield "partial-wrapped", 0, data[:offset(0, 4)], window(513, [rows[0], rows[1], rows[-1]], missing=509)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mio", required=True, type=Path)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="mio-records-") as tmp:
        work = Path(tmp)
        exe, path = work / "reader", work / "fixture"
        run([args.mio.resolve(), "build", HERE / "witness.mio", "--bunko-root", ROOT / "bunko", "-o", exe], ROOT)
        corpus, results = hashlib.sha256(), hashlib.sha256()
        for count, (name, slot, data, want) in enumerate(vectors(), 1):
            path.write_bytes(data)
            seen = run([exe, path, str(slot)], work, timeout=10)
            if seen != want:
                raise ValueError(f"{name}: got {seen[:220]!r}, expected {want[:220]!r}")
            label = name.encode() + b"\0"
            corpus.update(label + struct.pack("<qI", slot, len(data)) + data)
            results.update(label + seen)
        print(f"cases={count} corpus_sha256={corpus.hexdigest()} output_sha256={results.hexdigest()}")


if __name__ == "__main__":
    main()
