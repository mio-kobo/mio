"""Check V1/V2 file dispatch and retained V2 class windows against independent wire bytes."""
import argparse
import hashlib
import struct
import sys
import tempfile
from pathlib import Path
from typing import NamedTuple

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
from format.verify import checksum
from geometry.verify import HEADER_BYTES, Config, signed, vector
from harness import ROOT, run
from header.verify import header, with_crc

MAX = (1 << 52) - 1
CAPS = (4, 2, 2, 2, 2)
OFFSETS = (64, 448, 672, 896, 1120)
STRIDE = 1344
FIRST_CRITICAL_ROW = HEADER_BYTES + OFFSETS[0] + 64


class Row(NamedTuple):
    seq: int
    producer: int
    tick: int = 0
    actor: int = 0
    kind: int = 1
    value: int = 96
    context: int = 7
    detail: int = 102
    site: int = 42


class Meta(NamedTuple):
    head: int = 0
    overwritten: int = 0
    filtered: int = 0
    last: int = 0
    issued: int = 0
    generation: int = 0
    cycle: int = 0


def image(meta=Meta(), rows=(), cls=1, slot=0, sealed=True):
    producers = 129 if slot else 1
    prefix, _ = vector(Config(producers=producers, caps=CAPS, sealed=sealed))
    data = bytearray(prefix) + bytearray(STRIDE * producers)
    base = HEADER_BYTES + STRIDE * slot
    start = base + OFFSETS[cls - 1]
    struct.pack_into('<3Q', data, base, *meta[4:])
    struct.pack_into('<4Q', data, start, *meta[:4])
    for r in rows:
        body = struct.pack('<9Q', r.seq, r.tick, r.actor, r.kind, r.value, r.context, r.detail, r.producer, r.site)
        at = start + 64 + ((r.seq - 1) % CAPS[cls - 1]) * 80
        data[at:at + 80] = body + struct.pack('<Q', checksum(body))
    return data


def window(meta, rows=(), cls=1, missing=0, invalid=0, bad=0):
    cap = CAPS[cls - 1]
    return [max(1, meta.head - cap + 1), meta.head, cap, *meta[1:], missing, invalid, bad, len(rows),
            *(n for row in rows for n in row)]


EMPTY_INVALID = [1, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 1, 0]


def windows():
    empty = Meta()
    for cls in range(1, len(CAPS) + 1):
        yield f'empty-{cls}', image(), 'window', 0, cls, window(empty, cls=cls)
    meta = Meta(head=1, last=1, issued=1)
    for kind in range(1, 35):
        cls = 2 if kind == 12 else 3 if kind in (24, 25) else 4 if kind in (21, 22) else 5 if kind >= 27 else 1
        row = Row(1, 1, kind=kind)
        yield f'kind-{kind}', image(meta, [row], cls), 'window', 0, cls, window(meta, [row], cls)
    for kind, cls in ((12, 1), (3, 2), (21, 3), (24, 4), (0, 1), (27, 2)):
        row = Row(1, 1, kind=kind)
        yield f'wrong-kind-{kind}', image(meta, [row], cls), 'window', 0, cls, window(meta, cls=cls, invalid=1)
    for attr, value in [('producer', 0), ('producer', MAX+1), ('actor', 256), ('detail', 1 << 63), ('site', 1 << 63)]:
        bad = Row(1, 1)._replace(**{attr: value})
        yield f'bad-{attr}-{value}', image(meta, [bad]), 'window', 0, 1, window(meta, invalid=1)
    for seq in (0, 9):
        data = image(meta, [Row(1, 1)])
        struct.pack_into('<Q', data, FIRST_CRITICAL_ROW, seq)
        struct.pack_into('<Q', data, FIRST_CRITICAL_ROW + 72, checksum(data[FIRST_CRITICAL_ROW:FIRST_CRITICAL_ROW + 72]))
        yield f'bad-sequence-{seq}', data, 'window', 0, 1, window(meta, invalid=1)

    rows = [Row(1, 1, 4), Row(2, 3, 5), Row(3, 4, 6)]
    meta = Meta(head=3, last=4, issued=4, filtered=1)
    for name, middle in [('bad-time', rows[1]._replace(tick=3)), ('duplicate-producer', rows[1]._replace(producer=1)),
                         ('crc', rows[1]._replace(tick=777))]:
        data = image(meta, [rows[0], middle, rows[2]])
        if name == 'crc':
            data[FIRST_CRITICAL_ROW + 80 + 72] ^= 32
        yield name, data, 'window', 0, 1, window(meta, [rows[0], rows[2]], invalid=1)
    meta = Meta(head=3, last=6, issued=6, filtered=3)
    data = image(meta, [Row(1, 4), Row(2, 4), Row(3, 5)])
    yield 'producer-delta-through-hole', data, 'window', 0, 1, window(meta, [Row(1, 4)], invalid=2)
    meta = Meta(head=2, last=2, issued=2)
    # A surviving oldest row has no predecessor for a monotonicity comparison.
    wrapped = Meta(head=3, overwritten=1, last=3, issued=3)
    last = Row(3, 3, kind=12)
    data = image(wrapped, [Row(2, 1, kind=12), last], cls=2)
    yield 'ordinal-below-class', data, 'window', 0, 2, window(wrapped, [last], 2, invalid=1)

    rows = [Row(1, 1, kind=12), Row(2, 2, kind=12)]
    replacement = Row(3, 3, kind=12)
    for sealed in (False, True):
        for changed in (8, 48, 80):
            data = image(meta, rows, 2, sealed=sealed)
            at = HEADER_BYTES + OFFSETS[1] + 64
            updated = image(meta, [replacement], 2, sealed=sealed)
            data[at:at+changed] = updated[at:at+changed]
            yield f'wrap-{sealed}-{changed}', data, 'window', 0, 2, window(meta, rows[1:], 2, missing=int(not sealed), invalid=int(sealed))
    data = image(meta, rows, 2, sealed=False)
    new = image(meta, [replacement], 2, sealed=False)
    at = HEADER_BYTES + OFFSETS[1] + 64
    data[at+80:at+160] = new[at:at+80]
    yield 'nonoldest-next', data, 'window', 0, 2, window(meta, rows[:1], 2, invalid=1)
    for sealed in (False, True):
        data = image(empty, [Row(1, 1)], sealed=sealed)
        yield f'unpublished-in-unused-{sealed}', data, 'window', 0, 1, window(empty, bad=int(sealed))
        stale = Meta(head=3, last=2, issued=2)
        data = image(stale, [rows[1], replacement], 2, sealed=sealed)
        yield f'stale-mirrors-{sealed}', data, 'window', 0, 2, window(stale, [rows[1], replacement], 2, bad=int(sealed))
    limit = Meta(head=MAX, last=MAX, issued=MAX, overwritten=MAX-2)
    final = [Row(n, n, kind=12) for n in (MAX-1, MAX)]
    data = image(limit, final, 2, sealed=False)
    yield 'max-head', data, 'window', 0, 2, window(limit, final, 2)
    data = image(limit, [final[1], Row(MAX+1, MAX, kind=12)], 2, sealed=False)
    yield 'max-no-unpublished-successor', data, 'window', 0, 2, window(limit, final[1:], 2, invalid=1)
    yield 'over-limit', image(limit._replace(head=MAX+1), (), 2), 'window', 0, 2, EMPTY_INVALID

    meta = Meta(head=2, last=2, issued=2, generation=1)
    workers = [Row(1, 1, actor=1, kind=18), Row(2, 2, actor=257, kind=17)]
    yield 'retained-generations', image(meta, workers, slot=1), 'window', 1, 1, window(meta, workers)
    data = image(meta, [workers[0]._replace(actor=258), workers[1]], slot=1)
    yield 'other-worker', data, 'window', 1, 1, window(meta, workers[1:], invalid=1)
    active = Meta(head=1, last=1, issued=1)
    for actor, invalid in ((257, 0), ((MAX + 1) * 256 + 1, 1)):
        row = Row(1, 1, actor=actor, kind=17)
        data = image(active, [row], slot=1, sealed=False)
        yield f'unsealed-generation-{actor}', data, 'window', 1, 1, window(active, [] if invalid else [row], invalid=invalid)
    rows = [Row(i, i + 18) for i in range(1, 5)]
    for last, bad in ((21, 1), (22, 0)):
        meta = Meta(head=4, filtered=18, last=last, issued=22)
        data = image(meta, rows)
        for i in (2, 3):
            data[FIRST_CRITICAL_ROW + 80 * i + 72] ^= 1
        yield f'damaged-suffix-{last}', data, 'window', 0, 1, window(meta, rows[:2], invalid=2, bad=bad)
    # Two classes publish independently in one file, even with equal ticks.
    critical = Meta(head=2, last=6, issued=6)
    critical_rows = [Row(1, 1), Row(2, 6, kind=2)]
    alloc = Meta(head=4, last=5, issued=6, overwritten=2)
    alloc_rows = [Row(3, 4, kind=12), Row(4, 5, kind=12)]
    data = image(critical, critical_rows)
    start, end = HEADER_BYTES + OFFSETS[1], HEADER_BYTES + OFFSETS[2]
    data[start:end] = image(alloc, alloc_rows, 2)[start:end]
    yield 'critical-survives-alloc-wrap', data, 'window', 0, 1, window(critical, critical_rows)
    yield 'alloc-wrapped-alone', data, 'window', 0, 2, window(alloc, alloc_rows, 2)
    filtered = Meta(filtered=1, issued=1)
    yield 'filter-only', image(filtered, cls=3), 'window', 0, 3, window(filtered, cls=3)
    for at in (HEADER_BYTES+24, HEADER_BYTES+OFFSETS[0]+32):
        data = image(); data[at] = 1
        yield f'reserved-{at}', data, 'window', 0, 1, window(empty, bad=1)
    for slot, cls in ((-1, 1), (1, 1), (0, 0), (0, len(CAPS)+1)):
        yield f'bounds-{slot}-{cls}', image(), 'window', slot, cls, EMPTY_INVALID
    for op in ('short-input', 'changed-offset'):
        yield op, image(), op, 0, 1, EMPTY_INVALID


def files():
    data = image()
    for n in (7, 128, HEADER_BYTES-1, HEADER_BYTES, HEADER_BYTES+63, HEADER_BYTES+127, len(data)-1, len(data)+1):
        body = data[:n] if n <= len(data) else data + b'X'
        key = 'truncated_header' if n < HEADER_BYTES else 'read_records' if n < len(data) else 'trailing_bytes'
        yield f'v2-file-{n}', body, [f'trace.{key}', 'status=corrupt' if n > len(data) else 'status=incomplete', 0, 0, 'iie', 'iie']
    v1 = with_crc(header())
    for n in (128, 32959, 32960):
        yield f'v1-file-{n}', v1 + bytes(n-128), ['', '', n, 32960, 'hai', 'iie']
    for n in (127, 128):
        yield f'unknown-prefix-{n}', b'X'*n, ['trace.truncated_header' if n < 128 else 'trace.invalid_magic',
                                             'status=incomplete' if n < 128 else 'status=corrupt', 0, 0, 'iie', 'iie']
    field = bytearray(data); struct.pack_into('<Q', field, 128, 1)
    yield 'unsupported-capability', signed(field[:HEADER_BYTES]) + field[HEADER_BYTES:], ['trace.invalid_header', 'status=corrupt', 0, 0, 'iie', 'iie']
    yield 'open-error', None, ['trace.open_failed', '', 0, 0, 'iie', 'iie']


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--mio', type=Path, required=True)
    mio = parser.parse_args().mio.resolve()
    corpus, results = hashlib.sha256(), hashlib.sha256()
    count = 0
    with tempfile.TemporaryDirectory(prefix='mio-classes-') as tmp:
        work = Path(tmp)
        witness, path = work/'witness', work/'trace.bin'
        run([mio, 'build', HERE/'witness.mio', '--bunko-root', ROOT/'bunko', '-o', witness], ROOT)
        cases = [(name, data, 'file', 0, 1, expected) for name, data, expected in files()]
        cases.extend((name, data, op, slot, cls, ['', '', len(data), len(data), 'iie', 'hai', *expected])
                     for name, data, op, slot, cls, expected in windows())
        for name, data, op, slot, cls, expected in cases:
            if data is None:
                path.unlink(missing_ok=True)
            else:
                path.write_bytes(data)
            actual = run([witness, path, op, str(slot), str(cls)], work, timeout=8)
            wanted = ('\n'.join(map(str, expected)) + '\n').encode()
            if actual != wanted:
                raise ValueError(f'{name}: got {actual!r}, expected {wanted!r}')
            key = name.encode() + b'\0' + op.encode() + b'\0' + struct.pack('<qq', slot, cls)
            corpus.update(key + struct.pack('<q', -1 if data is None else len(data)) + (data or b''))
            results.update(key + struct.pack('<I', len(actual)) + actual)
            count += 1
    print(f'cases={count} corpus_sha256={corpus.hexdigest()} output_sha256={results.hexdigest()}')


if __name__ == '__main__':
    main()
