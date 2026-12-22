"""Check a merged V2 producer window and independently enumerate possible omitted histories."""
import argparse
import hashlib
import itertools
import struct
import sys
import tempfile
from pathlib import Path
from typing import NamedTuple

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
from geometry.verify import HEADER_BYTES
from classes.verify import CAPS, MAX, OFFSETS, STRIDE, Meta, Row, image
from harness import ROOT, run

KINDS = (3, 12, 24, 21)


class Track(NamedTuple):
    head: int = 0
    rows: tuple = ()
    filtered: int = 0


def sample(cls, head, ordinals, filtered=0, tick=10, actor=0):
    first = max(1, head - CAPS[cls - 1] + 1)
    return Track(head, tuple(Row(first+i, p, tick, actor, KINDS[cls-1]) for i, p in enumerate(ordinals)), filtered)


def wire(tracks, issued, sealed=True, slot=0, generation=0, cycle=0):
    data = image(Meta(issued=issued, generation=generation, cycle=cycle), slot=slot, sealed=sealed)
    base = HEADER_BYTES + slot * STRIDE
    for cls, track in enumerate(tracks, 1):
        meta = Meta(track.head, max(0, track.head-CAPS[cls-1]), track.filtered,
                    track.rows[-1].producer if track.rows else 0, issued, generation, cycle)
        start = base + OFFSETS[cls-1]
        end = start + 64 + 80 * CAPS[cls-1]
        data[start:end] = image(meta, track.rows, cls, slot, sealed)[start:end]
    return data


def feasible(tracks, issued):
    # Enumerate tiny legal histories, including the actual class identity of each
    # overwritten commit. A filter consumes a producer ordinal but no class ordinal.
    if issued > 10:
        raise ValueError('exhaustive oracle is limited to ten ordinals')
    known = {r.producer: (i, r.seq) for i, t in enumerate(tracks) for r in t.rows}
    hidden = [t.head-len(t.rows) for t in tracks] + [sum(t.filtered for t in tracks)]
    holes = [p for p in range(1, issued+1) if p not in known]
    if len(holes) != sum(hidden):
        return False
    symbols = [i for i, count in enumerate(hidden) for _ in range(count)]
    for assignment in itertools.permutations(symbols):
        fill = dict(zip(holes, assignment))
        counts = [0] * 4
        for p in range(1, issued+1):
            if p in known:
                cls, seq = known[p]
                counts[cls] += 1
                if counts[cls] != seq:
                    break
            elif fill[p] < 4:
                counts[fill[p]] += 1
        else:
            return True
    return False


def expected(tracks, issued, *, bad=0, generation=0, cycle=0, duplicates=(), regressions=(),
             row_errors=None, class_errors=(), removed=(), missing=None):
    tracks = [*tracks, *[Track()] * (len(CAPS) - len(tracks))]
    values = [issued, generation, cycle, bad, len(CAPS)]
    for i, t in enumerate(tracks):
        values += [t.head, max(0, t.head-CAPS[i]), t.filtered, (missing or {}).get(i, 0),
                   (row_errors or {}).get(i, 0), int(i in class_errors)]
    ordered = sorted((r for t in tracks for r in t.rows if r.producer not in duplicates and r not in removed),
                     key=lambda r: r.producer)
    return [*values, len(duplicates), *duplicates, len(regressions), *regressions, len(ordered),
            *(n for r in ordered for n in r)]


def cases():
    empty = Track()
    all_empty = [empty] * 4
    yield 'empty', wire(all_empty, 0), 0, expected(all_empty, 0)
    interleave = [sample(1, 2, [1, 6]), sample(2, 2, [2, 5]), sample(3, 1, [4]), sample(4, 1, [3])]
    yield 'all-classes-tied-clock', wire(interleave, 6, cycle=1), 0, expected(interleave, 6, cycle=1)
    # Vary only the two missing producer ordinals. Both frequent classes lost
    # one oldest commit. Their deadlines compete for real available ordinals.
    for order in ('CALAL', 'LCAAL'):
        for holes in itertools.combinations(range(1, 8), 2):
            kept = [p for p in range(1, 8) if p not in holes]
            by_class = {letter: [p for name, p in zip(order, kept) if name == letter] for letter in 'CAL'}
            # Isolate collective feasibility; the preceding class reader already
            # diagnoses intrinsic violations within each class.
            if min(by_class['A'][0], by_class['L'][0]) < 2:
                continue
            tracks = [sample(1, 1, by_class['C']), sample(2, 3, by_class['A']), sample(3, 3, by_class['L']), empty]
            yield f'competing-{order}-{holes}', wire(tracks, 7), 0, expected(tracks, 7, bad=int(not feasible(tracks, 7)))
    for holes in itertools.combinations(range(1, 6), 2):
        a, c, b = (p for p in range(1, 6) if p not in holes)
        if a < 2:
            continue
        tracks = [sample(1, 1, [c]), sample(2, 3, [a, b]), empty, Track(filtered=1)]
        yield f'filter-and-drop-{holes}', wire(tracks, 5), 0, expected(tracks, 5, bad=int(not feasible(tracks, 5)))
    tail_filter = [sample(1, 1, [1]), empty, Track(filtered=1), empty]
    yield 'tail-filter', wire(tail_filter, 2), 0, expected(tail_filter, 2)
    for sealed in (False, True):
        collide = [sample(1, 2, [1, 4]), sample(2, 2, [1, 5]), sample(3, 1, [1]), sample(4, 1, [6])]
        yield f'three-way-collision-{sealed}', wire(collide, 6, sealed), 0, expected(collide, 6, duplicates=[1])
        for issued in (0, 2):
            tracks = [sample(1, 1, [1]), empty, empty, empty]
            yield f'counter-lag-{issued}-{sealed}', wire(tracks, issued, sealed), 0, expected(
                tracks, issued, bad=int(sealed), class_errors=[0] if sealed and issued == 0 else [])
    collide = [sample(1, 2, [1, 5]), sample(2, 2, [1, 4]), sample(3, 2, [4, 6]), sample(4, 1, [7])]
    yield 'two-distinct-collisions', wire(collide, 7), 0, expected(collide, 7, duplicates=[1, 4])
    tracks = [sample(1, 1, [1]), sample(2, 3, [2, 3]), empty, empty]
    yield 'open-accounting-provisional', wire(tracks, 4, False), 0, expected(tracks, 4)
    tracks = [sample(1, 1, [1]), sample(2, 2, [2, 3]), empty, empty]
    data = wire(tracks, 4, False)
    offset = HEADER_BYTES + OFFSETS[1] + 64
    struct.pack_into('<Q', data, offset, 3)  # unpublished overwrite; all other bytes still from class_seq 1
    yield 'unsealed-class-overwrite', data, 0, expected(tracks, 4, missing={1: 1}, removed=tracks[1].rows[:1])
    clocks = [sample(1, 1, [1], tick=30), sample(2, 1, [2], tick=10), sample(3, 1, [3], tick=11), empty]
    yield 'clock-regression', wire(clocks, 3), 0, expected(clocks, 3, regressions=[2])
    multi = [sample(1, 1, [1], actor=257), empty, empty, empty]
    data = wire(multi, 1, slot=1, generation=1)
    main = [sample(1, 1, [1]), empty, empty, empty]
    data[HEADER_BYTES:HEADER_BYTES+STRIDE] = wire(main, 1)[HEADER_BYTES:]
    yield 'different-slots-main', data, 0, expected(main, 1)
    yield 'different-slots-worker', data, 1, expected(multi, 1, generation=1)
    tracks = [empty, sample(2, MAX, [MAX-1, MAX]), empty, empty]
    yield 'max-sparse', wire(tracks, MAX), 0, expected(tracks, MAX)
    broken = [sample(1, 1, [1]), empty, empty, empty]
    data = wire(broken, 1)
    data[HEADER_BYTES + 128 + 72] ^= 1
    yield 'only-row-damaged', data, 0, expected(broken, 1, row_errors={0: 1}, removed=broken[0].rows)
    data = wire(all_empty, 0)
    data[HEADER_BYTES+24] = 1
    yield 'bad-shared-metadata', data, 0, expected(all_empty, 0, bad=1, class_errors=range(len(CAPS)))
    data = wire(all_empty, 0)
    data[HEADER_BYTES+OFFSETS[2]+32] = 1
    yield 'bad-single-class-metadata', data, 0, expected(all_empty, 0, class_errors=[2])
    extreme = [Track(filtered=MAX), Track(filtered=MAX), empty, empty]
    yield 'multiple-maximum-counters', wire(extreme, MAX), 0, expected(extreme, MAX, bad=1)
    unknown = Track(filtered=(1 << 63) - 1)
    huge = [unknown, unknown, empty, empty]
    yield 'untrusted-counts', wire(huge, 1), 0, expected(huge, 1, class_errors=[0, 1])
    huge[2] = Track(filtered=2)
    yield 'known-excess-with-unknown-counts', wire(huge, 1), 0, expected(huge, 1, bad=1, class_errors=[0, 1, 2])
    # The unusable head hides its class window, but the independent filtered
    # word in the same 64-byte header can still prove an excessive subtotal.
    for issued, bad in ((2, 1), (4, 0)):
        data = wire(all_empty, issued)
        struct.pack_into('<3Q', data, HEADER_BYTES + OFFSETS[1], 1 << 63, 0, 3)
        yield f'bad-head-known-filter-{issued}', data, 0, expected(all_empty, issued, bad=bad, class_errors=[1])
    for slot in (-1, 1):
        yield f'invalid-slot-{slot}', wire(all_empty, 0), slot, [0, 0, 0, 1, 0, 0, 0, 0]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--mio', type=Path, required=True)
    mio = parser.parse_args().mio.resolve()
    corpus, output = hashlib.sha256(), hashlib.sha256()
    count = 0
    with tempfile.TemporaryDirectory(prefix='mio-producers-') as tmp:
        work = Path(tmp)
        witness, path = work / 'witness', work / 'trace.bin'
        run([mio, 'build', HERE/'witness.mio', '--bunko-root', ROOT/'bunko', '-o', witness], ROOT)
        for name, data, slot, wanted in cases():
            path.write_bytes(data)
            actual = run([witness, path, str(slot)], work, timeout=8)
            if actual != ('\n'.join(map(str, wanted))+'\n').encode():
                raise ValueError(f'{name}: got {actual!r}, expected {wanted!r}')
            key = name.encode() + b'\0' + struct.pack('<q', slot)
            corpus.update(key + struct.pack('<I', len(data)) + data)
            output.update(key + struct.pack('<I', len(actual)) + actual)
            count += 1
    print(f'cases={count} corpus_sha256={corpus.hexdigest()} output_sha256={output.hexdigest()}')


if __name__ == '__main__':
    main()
