"""Check V2 GC and thread evidence when specific classes lose their history."""
import argparse
from collections import Counter, deque
import hashlib
import struct
import sys
import tempfile
from pathlib import Path
from typing import NamedTuple

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
from checks.verify import capture
from format.verify import checksum
from geometry.verify import HEADER_BYTES, Config, vector
from harness import ROOT, run

START, END, GC, GC_END, MARK, MARK_END, SWEEP, SWEEP_END, REQ, ACK, UNACK, ALLOC = range(1, 13)
EPOCH, END_EPOCH, CREATE, EXIT = 15, 16, 17, 18
WAIT, LOCK, UNLOCK = 21, 24, 25
PHASES = (GC, MARK, MARK_END, SWEEP, SWEEP_END, GC_END)


class E(NamedTuple):
    kind: int
    context: int = 0
    filtered: bool = False
    actor: int = -1
    bad: bool = False
    ordinal: int = 0
    tick: int = -1


def stream(main, worker=(), *, caps=(16, 2, 2, 2, 2), seal=True, cycle_hint=None):
    prods = 129 if worker else 1
    prefix, _ = vector(Config(producers=prods, caps=caps, sealed=seal))
    stride = 64 * (1 + len(caps)) + 80 * sum(caps)
    data = bytearray(prefix) + bytearray(prods * stride)
    # Class totals are computed from the independent source history and its
    # retained suffix. They do not depend on trace.read_class or the checker.
    stats = [[c+1, cap, 0, 0, 0, 0, 0, 0, -1, -1] for c, cap in enumerate(caps)]
    duplicates = 0
    for slot, program in enumerate([main, worker] if worker else [main]):
        retained = [deque(maxlen=cap) for cap in caps]
        head, filtered = [0]*len(caps), [0]*len(caps)
        cycle, generation = 0, 0
        for ordinal, op in enumerate(program, 1):
            e = E(op) if isinstance(op, int) else op
            c = 1 if e.kind == ALLOC else 2 if e.kind in (LOCK, UNLOCK) else 3 if e.kind in (21,22) else 4 if 27 <= e.kind <= 34 else 0
            if e.kind == GC:
                cycle = ordinal
            actor = slot if e.actor < 0 else e.actor
            generation = max(generation, actor // 256)
            if e.filtered:
                filtered[c] += 1
                continue
            head[c] += 1
            tick = ordinal * 10 if e.tick < 0 else e.tick
            context = cycle if e.kind in PHASES and not e.context else e.context
            body = struct.pack('<9Q', head[c], tick, actor, e.kind, int(e.kind == GC), context, 0, e.ordinal or ordinal, 0)
            record = body + struct.pack('<Q', checksum(body) ^ int(e.bad))
            retained[c].append((head[c], tick, e.ordinal or ordinal, e.bad, record))
        base = HEADER_BYTES + slot*stride
        struct.pack_into('<3Q', data, base, len(program), generation, cycle if slot or cycle_hint is None else cycle_hint)
        at = base+64
        all_ordinals = []
        for c, (rows, cap) in enumerate(zip(retained, caps)):
            drop = max(0, head[c]-cap)
            struct.pack_into('<4Q', data, at, head[c], drop, filtered[c], rows[-1][2] if rows else 0)
            s = stats[c]
            s[3] += drop
            s[4] += filtered[c]
            for seq, tick, ordinal, bad, row in rows:
                pos = at + 64 + (seq-1) % cap * 80
                data[pos:pos+80] = row
                if bad:
                    s[6] += 1
                else:
                    all_ordinals.append(ordinal)
                    s[2] += 1
                    s[8] = tick if s[8] < 0 else min(s[8], tick)
                    s[9] = max(s[9], tick)
            at += 64+cap*80
        duplicates += sum(n for n in Counter(all_ordinals).values() if n>1)
    return data, stats, sum(s[2] for s in stats)-duplicates


def gc_cycle(middle=()):
    return [GC, MARK, *middle, MARK_END, SWEEP, SWEEP_END, GC_END]


def elapsed(program):
    kinds = [e if isinstance(e, int) else e.kind for e in program]
    return 10 * (kinds.index(GC_END) - kinds.index(GC))


def cases():
    # Counts prefixed with '+' require positive evidence; their exact number
    # depends on how a checker groups observations of the same missing fact.
    main = [START, *gc_cycle(), END]
    yield 'single-cycle', main, [], {}, dict(local_ticks=elapsed(main), local_insufficient=0, insufficient=0)
    two = [START, *gc_cycle(), *gc_cycle([ALLOC, ALLOC, ALLOC]), END]
    yield 'two-paired-cycles', two, [], {}, dict(local_ticks=130, local_insufficient=0, insufficient='+')
    yield 'cycle-hint-stale-genuine-start', two, [], dict(cycle_hint=2), dict(local_ticks=130, bad=1, insufficient='+')
    # An ALLOC preceding the oldest retained critical row cannot be the lost GC_START.
    old = [START, GC, ALLOC, MARK, MARK_END, SWEEP, SWEEP_END, GC_END, END]
    for hint, bad in ((2, 0), (3, 1)):
        yield f'cycle-hint-in-critical-prefix-{hint}', old, [], dict(caps=(4,2,2,2,2),cycle_hint=hint), dict(bad=bad, insufficient='+')
    # No retained row occupies ordinal 8, but all critical rows are present.
    hidden = [START, *gc_cycle(), E(ALLOC, filtered=True), END]
    yield 'cycle-hint-in-noncritical-gap', hidden, [], dict(cycle_hint=8), dict(local_ticks=50, bad=1, insufficient='+')
    yield 'unsealed-cycle-hint', main, [], dict(cycle_hint=0, seal=False), dict(local_ticks=50, insufficient='+')
    for kind, hidden in ((ALLOC, False), (WAIT, False), (ALLOC, True)):
        middle = [E(kind, filtered=hidden)] * 5
        w = [CREATE, E(REQ,1), E(EPOCH,1), *gc_cycle(middle), E(END_EPOCH,1), EXIT]
        yield f'worker-flood-{kind}-{hidden}', [START, END], w, {}, dict(local_ticks=elapsed(w), local_insufficient=0, insufficient='+')
    w = [CREATE, LOCK, E(UNLOCK, filtered=True), E(REQ,1), E(EPOCH,1), *gc_cycle(), E(END_EPOCH,1), EXIT]
    yield 'lock-uncertain-cycle-intact', [START, END], w, {}, dict(local_ticks=elapsed(w), local_insufficient='+', insufficient='+')
    w = [CREATE, LOCK, E(ALLOC, filtered=True), E(REQ,1), E(EPOCH,1), *gc_cycle(), E(END_EPOCH,1), UNLOCK, EXIT]
    yield 'lock-proved-held', [START, END], w, {}, dict(local_confirmed='+', confirmed='+', seq=[6], insufficient='+')
    phases = [GC, E(MARK, filtered=True), MARK_END, SWEEP, SWEEP_END, GC_END]
    yield 'critical-phase-filter', [START, *phases, END], [], {}, dict(local_insufficient='+', insufficient='+')
    yield 'critical-cycle-overwritten', main, [], dict(caps=(4,2,2,2,2)), dict(local_insufficient='+', insufficient='+')
    # The checksum alone is wrong. A hidden phase could have been legal.
    yield 'critical-phase-checksum', [START,GC,E(MARK,bad=True),MARK_END,SWEEP,SWEEP_END,GC_END,END], [], {}, dict(local_insufficient='+', insufficient='+', bad=1)
    # Both candidates for ordinal two are excluded from protocol evidence.
    yield 'collision-with-gc-start', [START,GC,E(ALLOC,ordinal=2),MARK,MARK_END,SWEEP,SWEEP_END,GC_END,END], [], {}, dict(local_insufficient='+', insufficient='+', bad=1)
    yield 'second-cycle-after-gap', [START,*phases,*gc_cycle(),END], [], {}, dict(local_ticks=50, local_insufficient='+', insufficient='+')
    present = [CREATE,E(ACK,1),E(UNACK,1),EXIT]
    yield 'missing-request-only-alloc-filtered', [START,E(ALLOC,filtered=True),END], present, {}, dict(confirmed='+', insufficient='+', epochs=[1])
    yield 'request-could-be-filtered', [START,E(REQ,1,filtered=True),END], present, {}, dict(insufficient='+')
    w = [CREATE,E(ALLOC,filtered=True),E(ALLOC,actor=257),EXIT]
    yield 'alloc-hole-cannot-hide-generation', [START,END], w, {}, dict(local_confirmed='+', confirmed='+', seq=[3], insufficient='+')
    w = [CREATE,E(EXIT,filtered=True),E(CREATE,filtered=True,actor=257),E(ALLOC,actor=257),E(EXIT,actor=257)]
    yield 'critical-hole-could-hide-generation', [START,END], w, {}, dict(local_insufficient='+', insufficient='+')
    yield 'live-at-seal-alloc-tail', [START,END], [CREATE,E(ALLOC,filtered=True)], {}, dict(open_at_seal=1,confirmed='+',insufficient='+')
    yield 'critical-tail-could-hide-exit', [START,END], [CREATE,E(EXIT,filtered=True)], {}, dict(local_possible='+',insufficient='+')
    yield 'live-unsealed', [START], [CREATE], dict(seal=False), dict(local_possible='+', possible='+', insufficient='+')
    w = [CREATE,E(ACK,1),E(UNACK,1),EXIT]
    yield 'cross-worker-ack', [START,E(REQ,1),E(EPOCH,1),E(END_EPOCH,1),END], w, {}, dict(local_insufficient=0,insufficient=0)
    yield 'unsealed-request-unknown', [START], [CREATE,E(ACK,1),E(UNACK,1),EXIT], dict(seal=False), dict(insufficient='+')
    duration = (1 << 62) + 1
    def timed(start, finish, token):
        return [E(start,tick=0), E(REQ,token,tick=0), E(EPOCH,token,tick=0), *[E(k,tick=0) for k in PHASES[:-1]],
                E(GC_END,tick=duration), E(END_EPOCH,token,tick=duration), E(finish,tick=duration)]
    yield 'two-clock-sums-overflow', timed(START,END,1), timed(CREATE,EXIT,2), {}, dict(local_ticks=duration, gc_ticks=-1, insufficient='+')


def take(vals, n):
    return [next(vals) for _ in range(n)]


def observed(out):
    vals = iter(int(line) if line not in (b'hai', b'iie') else int(line == b'hai') for line in out.splitlines())
    facts = {key: next(vals) for key in ('local_confirmed', 'local_possible', 'local_insufficient', 'open_at_seal', 'local_ticks')}
    facts['seq'] = take(vals, facts['local_confirmed'])
    facts.update({key: next(vals) for key in ('events','confirmed','possible','insufficient','gc_ticks','bad','missing','dropped','filtered','sealed')})
    facts['epochs'] = take(vals, next(vals))
    facts['classes'] = [take(vals, 10) for _ in range(next(vals))]
    if list(vals):
        raise ValueError('unexpected output suffix')
    return facts


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--mio', type=Path, required=True)
    mio = parser.parse_args().mio.resolve()
    corpus, output = hashlib.sha256(), hashlib.sha256()
    with tempfile.TemporaryDirectory(prefix='mio-class-checks-') as tmp:
        work = Path(tmp)
        witness, path = work/'witness', work/'trace.bin'
        run([mio,'build',HERE/'witness.mio','--bunko-root',ROOT/'bunko','-o',witness],ROOT)
        vectors = list(cases())
        for name, main_program, worker, args, overrides in vectors:
            data, stats, events = stream(main_program, worker, **args)
            path.write_bytes(data)
            out = run([witness,path,str(int(bool(worker)))],work,timeout=10)
            facts = observed(out)
            expected = dict(local_confirmed=0,open_at_seal=0,local_ticks=0,events=events,confirmed=0,bad=0,missing=0,epochs=[],
                            dropped=sum(c[3] for c in stats),filtered=sum(c[4] for c in stats),
                            sealed=int(args.get('seal',True)),classes=stats)
            expected.update(overrides)
            expected.setdefault('gc_ticks', expected['local_ticks'])
            for key,val in expected.items():
                ok = facts[key] > 0 if val == '+' else (set(val) <= set(facts[key]) if key == 'seq' else facts[key] == val)
                if not ok:
                    raise ValueError(f'{name}/{key}: got {facts[key]}, expected {val}')
            corpus.update(name.encode()+b'\0'+data); output.update(name.encode()+b'\0'+out)
        data = capture([START,(GC,2,0),(MARK,2,0),(MARK_END,2,0),(SWEEP,2,0),(SWEEP_END,2,0),(GC_END,2,0),END])
        path.write_bytes(data); out = run([witness,path,'0'],work,timeout=10)
        if out != b'8\n0\n50\n0\n1\niie\n':
            raise ValueError(f'V1 compatibility: {out!r}')
        corpus.update(b'old-v1\0'+data); output.update(b'old-v1\0'+out)
    print(f'cases={len(vectors)+1} corpus_sha256={corpus.hexdigest()} output_sha256={output.hexdigest()}')


if __name__ == '__main__':
    main()
