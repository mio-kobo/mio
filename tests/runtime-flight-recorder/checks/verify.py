"""Exercise the native V1 checker against independent observations of producer-local events."""

import argparse
import hashlib
import struct
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
from harness import ROOT, run
from header.verify import DONE, header, with_crc
from records.verify import CAPACITY, RING, offset, write_row

START, END = 1, 2
GC_START, GC_END, MARK_START, MARK_END, SWEEP_START, SWEEP_END = range(3, 9)
REQUEST, PARK_ENTER, PARK_EXIT = 9, 10, 11
ALLOC, RECLAIM, EPOCH_ENTER, EPOCH_EXIT, CREATE, EXIT = 12, 14, 15, 16, 17, 18
LOCK, UNLOCK = 24, 25
FIELDS = ("confirmed", "possible", "insufficient", "gc_ticks", "bad", "missing", "dropped", "events", "complete")


def capture(main, worker=(), *, seal=DONE, worker_ticks=()):
    rings = 129 if worker else 1
    data = bytearray(with_crc(header(rings=rings, flags=0, seal=seal))) + bytearray(RING * rings)
    for slot, events in enumerate((main, worker) if worker else (main,)):
        struct.pack_into("<Q", data, 128 + slot * RING, len(events))
        for seq, event in enumerate(events, 1):
            if seq <= len(events) - CAPACITY:
                continue
            kind, context, actor = event if isinstance(event, tuple) else (event, 0, slot)
            # A worker's clock values precede every main event, even if it acknowledges a main request.
            ticks = (0 if slot else 10000) + 10 * seq
            if slot and worker_ticks:
                ticks = worker_ticks[seq - 1]
            value = 1 if kind == GC_START else 0
            write_row(data, slot, seq, (seq, ticks, actor, kind, value, context, 0))
    return data


def epoch(number):
    return [(kind, number, 0) for kind in (REQUEST, EPOCH_ENTER, EPOCH_EXIT)]


def verdict(events, *, confirmed=0, possible=0, insufficient=0, gc_ticks=0, bad=0,
            missing=0, dropped=0, complete=True):
    # Positive verdict counts can cover several contradictions implied by one row.
    return (confirmed, possible, insufficient, gc_ticks, bad, missing, dropped, events, complete)


def vectors():
    yield "main-lifetime", capture([START, END]), verdict(2)
    cycle = [(kind, 2, 0) for kind in (GC_START, MARK_START, MARK_END, SWEEP_START, SWEEP_END, RECLAIM, GC_END)]
    main = [START, *cycle, END]
    yield "complete-gc", capture(main), verdict(9, gc_ticks=60)

    # Resuming uses the original observed park epoch, even after the collector passed another one.
    collector = [START, *epoch(1), *epoch(2), END]
    worker = [CREATE, (PARK_ENTER, 1, 1), (PARK_EXIT, 1, 1), EXIT]
    straddles = (10012, 10025, 10075, 10079)
    yield "acknowledged-across-two-epochs", capture(collector, worker, worker_ticks=straddles), verdict(12)
    yield "overlapping-clock-domains", capture(collector, worker), verdict(12)
    wrong_exit = [CREATE, (PARK_ENTER, 1, 1), (PARK_EXIT, 2, 1), EXIT]
    yield "mismatched-park-epoch", capture(collector, wrong_exit), verdict(12, confirmed="+")
    yield "request-absent", capture([START, END], worker), verdict(6, confirmed="+")
    duplicate = [START, *epoch(1), *epoch(1), END]
    yield "duplicate-request", capture(duplicate, worker), verdict(12, confirmed="+")
    yield "unsealed-missing-request", capture([START, END], worker, seal=0), verdict(6, insufficient="+", complete=False)

    worker = [CREATE, LOCK, UNLOCK, EXIT, (CREATE, 0, 257), (EXIT, 0, 257)]
    yield "worker-slot-reused", capture([START, END], worker), verdict(8)
    yield "stale-generation", capture([START, END], [*worker, (CREATE, 0, 1), (EXIT, 0, 1)]), verdict(10, confirmed="+")
    yield "worker-event-on-main", capture([START, CREATE, END]), verdict(3, confirmed="+")
    # Producer-local pairs cannot be completed by another stream, even for equal context values.
    yield "different-lock-owners", capture([START, LOCK, END], [CREATE, UNLOCK, EXIT]), verdict(6, confirmed="+")
    yield "open-unsealed-lock", capture([START, LOCK], seal=0), verdict(2, possible="+", insufficient="+", complete=False)

    out_of_order = main.copy()
    out_of_order[3], out_of_order[4] = out_of_order[4], out_of_order[3]
    yield "swapped-gc-phases", capture(out_of_order), verdict(9, confirmed="+")
    hole = capture(main)
    hole[offset(0, 4) + 56] ^= 1
    yield "corrupt-mid-cycle", hole, verdict(8, insufficient="+", bad=1)

    tail = capture([START, LOCK, UNLOCK, END], seal=0)
    yield "missing-tail-rows", tail[:offset(0, 3)], verdict(2, possible="+", insufficient="+", missing=2, complete=False)
    overwritten = [START, LOCK, UNLOCK] + [ALLOC] * (CAPACITY - 2) + [END]
    yield "overwritten-lock-acquire", capture(overwritten), verdict(CAPACITY, insufficient="+", dropped=2)

    yield "owner-request-goes-backward", capture([START, *epoch(2), *epoch(1), END], [CREATE, EXIT]), verdict(10, confirmed="+")
    parked = [CREATE, (PARK_ENTER, 1, 1), ALLOC, (PARK_EXIT, 1, 1), EXIT]
    yield "allocation-during-ack", capture([START, *epoch(1), END], parked), verdict(10, confirmed=1)
    owner = [START, (REQUEST, 1, 0), (EPOCH_ENTER, 1, 0), (PARK_ENTER, 1, 0),
             (PARK_EXIT, 1, 0), (EPOCH_EXIT, 1, 0), END]
    yield "owner-acknowledges-self", capture(owner, [CREATE, EXIT]), verdict(9, confirmed="+")
    generations = [CREATE, (EXIT, 0, 257), EXIT, (CREATE, 0, 257), (EXIT, 0, 257)]
    yield "premature-exit-then-valid-exit", capture([START, END], generations), verdict(7, confirmed=1)

    # The damaged third row may hide a GC_START. The retained PROCESS_START at 1 cannot.
    for context in (1, 3):
        phases = [(kind, context, 0) for kind in (MARK_START, MARK_END, SWEEP_START, SWEEP_END, RECLAIM, GC_END)]
        data = capture([START, ALLOC, (GC_START, 3, 0), *phases, END])
        data[offset(0, 3) + 56] ^= 1
        yield f"gc-origin-after-gap-{context}", data, verdict(9, confirmed="+" if context == 1 else 0,
                                                             insufficient="+", bad=1)
    for actor in (1, 257):
        rows = [CREATE, EXIT, (CREATE, 0, 257), (ALLOC, 0, 257), (EXIT, 0, actor),
                (CREATE, 0, actor + 256), (EXIT, 0, actor + 256)]
        data = capture([START, END], rows)
        data[offset(1, 4) + 56] ^= 1
        yield f"worker-generation-after-gap-{actor}", data, verdict(8, confirmed="+" if actor == 1 else 0,
                                                                   insufficient="+", bad=1)

    collector = [START, *(event for n in range(1, 9) for event in epoch(n)), END]
    first_park = [(PARK_ENTER, 8, 1), (PARK_EXIT, 8, 1)]
    # During an owner handoff, both completed calls can read epoch 8.
    yield "same-epoch-two-park-calls", capture(collector, [CREATE, *first_park, *first_park, EXIT]), verdict(32)
    reversed_park = [(PARK_ENTER, 7, 1), (PARK_EXIT, 7, 1)]
    yield "park-epoch-regression", capture(collector, [CREATE, *first_park, *reversed_park, EXIT]), verdict(32, confirmed="+")


def check(name, stdout, expected):
    raw = stdout.decode("ascii").splitlines()
    if len(raw) != len(FIELDS) or raw[-1] not in ("hai", "iie") or not all(s.isdecimal() for s in raw[:-1]):
        raise ValueError(f"{name}: malformed native check output")
    observed = (*map(int, raw[:-1]), raw[-1] == "hai")
    for field, value, want in zip(FIELDS, observed, expected):
        if not (value > 0 if want == "+" else value == want):
            raise ValueError(f"{name}: {field}={value}, expected {want}; observed={observed}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mio", required=True, type=Path)
    args = parser.parse_args()
    corpus, results = hashlib.sha256(), hashlib.sha256()
    with tempfile.TemporaryDirectory(prefix="mio-checks-") as tmp:
        work = Path(tmp)
        exe, path = work / "check", work / "fixture"
        run([args.mio.resolve(), "build", HERE / "witness.mio", "--bunko-root", ROOT / "bunko", "-o", exe], ROOT)
        for count, (name, data, expected) in enumerate(vectors(), 1):
            path.write_bytes(data)
            seen = run([exe, path], work, timeout=15)
            check(name, seen, expected)
            label = name.encode() + b"\0"
            corpus.update(label + struct.pack("<I", len(data)) + data)
            results.update(label + seen)
    print(f"cases={count} corpus_sha256={corpus.hexdigest()} output_sha256={results.hexdigest()}")


if __name__ == "__main__":
    main()
