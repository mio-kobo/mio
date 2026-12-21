"""Execute signed Darwin V2 hooks and verify their actual per-class windows."""
import argparse
import platform
import re
import stat
import struct
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
from geometry.verify import HEADER_BYTES, Config, vector
from harness import build_private_driver, checksum, run
from publication.verify import limits, require

CAPS = (16, 8, 4, 2, 2)


def history(mode):
    # Field order is kind, value, context, detail. The cycle starts at producer
    # ordinal 11 even though this is only the sixth critical event.
    program = [(k, 0, 0, 0) for k in (1, 12, 21, 22, 24, 25, 19, 20)]
    program += [(9, 0, 1, 0), (15, 0, 1, 0), (3, 1, 11, 0), (5, 0, 11, 0)]
    program += [(12 if mode == 'alloc' else 23, v, 110, 117) for v in range(37, 0, -1)]
    return program + [(k, 0, 11, 0) for k in (6, 7, 8, 4)] + [(16, 0, 1, 0), (2, 0, 0, 0)]


def check_capture(path, mode):
    data = path.read_bytes()
    hz, = struct.unpack_from('<Q', data, 48)
    require(hz > 1, 'runtime did not replace placeholder clock frequency')
    header, _ = vector(Config(flags=0, hz=hz, runtime='priority-test',
                              build='native hook witness', caps=CAPS))
    require(data[:HEADER_BYTES] == header and len(data) == HEADER_BYTES + 64*(1 + len(CAPS)) + 80*sum(CAPS), 'incorrect header or mapping length')
    grouped = [[] for _ in CAPS]
    program = history(mode)
    for ordinal, fields in enumerate(program, 1):
        kind = fields[0]
        c = 1 if kind == 12 else 2 if kind in (24, 25) else 3 if kind in (21, 22) else 0
        grouped[c].append((ordinal, fields))
    expect = bytearray(header) + bytearray(len(data) - HEADER_BYTES)
    struct.pack_into('<3Q', expect, HEADER_BYTES, len(program), 0, 11)
    at, ticks, gcticks = HEADER_BYTES + 64, {}, {}
    for cap, group in zip(CAPS, grouped):
        head = len(group)
        struct.pack_into('<4Q', expect, at, head, max(0, head-cap), 0, group[-1][0] if group else 0)
        for seq, (ordinal, fields) in enumerate(group, 1):
            if seq <= head - cap:
                continue
            p = at + 64 + (seq-1) % cap * 80
            tick, = struct.unpack_from('<Q', data, p+8)
            ticks[ordinal] = tick
            if fields[0] in (3, 4):
                gcticks[fields[0]] = tick
            body = struct.pack('<9Q', seq, tick, 0, *fields, ordinal, 0)
            expect[p:p+80] = body + struct.pack('<Q', checksum(body))
        at += 64 + 80*cap
    require(data == expect, 'published bytes differ from source history, including checksums or unused slots')
    ordered = [tick for _, tick in sorted(ticks.items())]
    require(ordered[0] > 0 and ordered == sorted(ordered), 'counter regressed within its producer')
    return len(ticks), sum(max(0, len(g)-c) for c, g in zip(CAPS, grouped)), gcticks


def check_leaf(image, bounds):
    # Inspect linked instructions, including resolved branches. No calls, GC
    # polls, syscall, atomic retry or allocation path can escape this leaf.
    code = run(['otool', '-tvV', image], image.parent).decode()
    rows = [(int(a, 16), op, args) for a, op, args in
            re.findall(r'^([0-9a-f]{16})\s+(\S+)[ \t]*([^\n]*)$', code, re.M)]
    first, end = map(int, bounds.split())
    leaf = rows[first:end]
    require(0 <= first < end <= len(rows) and leaf[-1][1] == 'ret', 'invalid native leaf bounds')
    allowed = set('mov movk adrp add sub ldr stp str lsr lsl and ldp mrs madd dmb stlr ret nop mul'.split())
    for addr, op, args in leaf:
        if op in ('b', 'cbz', 'cbnz'):
            target = int(args.strip().split()[-1], 16)
            require(addr < target <= leaf[-1][0], 'unexpected loop or external branch in recorder')
        else:
            require(op in allowed and (op != 'mrs' or 'cntvct_el0' in args.lower()), f'unexpected hook instruction {op} {args}')


def verify(mio, work):
    builder = build_private_driver(mio, HERE / 'driver.mio', work)
    for mode in ('alloc', 'critical'):
        directory = work / mode
        directory.mkdir()
        image, capture = directory/'image', directory/'capture.mttd'
        bounds = run([builder, image, mode], directory)
        run(['codesign', '--verify', '--strict', image], directory)
        check_leaf(image, bounds)
        run([image], directory, preexec_fn=limits, timeout=10)
        require(stat.S_IMODE(capture.stat().st_mode) == 0o600, 'unexpected capture permissions')
        n, drop, cycle = check_capture(capture, mode)
        result = run([mio, '--lang=en-US', 'trace', 'check', capture], directory)
        values = dict(line.split('=', 1) for line in result.decode().splitlines())
        expected = dict(status='complete', history='lossy', events=str(n), dropped=str(drop),
                        confirmed='0', invalid_records_or_metadata='0', missing_records='0', filtered='0')
        expected['class.critical.dropped'] = str(0 if mode == 'alloc' else drop)
        expected['class.alloc.dropped'] = str(drop if mode == 'alloc' else 0)
        expected['gc_ticks'] = str(cycle[4] - cycle[3] if mode == 'alloc' else 0)
        require(all(values[k] == v for k, v in expected.items()), f'{mode}: reader disagrees with retained bytes')
    print('signed V2 native hooks, register preservation, complete GC and class-specific overwrites verified')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--mio', type=Path, required=True)
    parser.add_argument('--evidence-dir', type=Path)
    args = parser.parse_args()
    if (platform.system(), platform.machine()) != ('Darwin', 'arm64'):
        parser.error('Darwin ARM64 host required')
    if args.evidence_dir:
        args.evidence_dir.mkdir(parents=True, exist_ok=True)
        verify(args.mio.resolve(), args.evidence_dir.resolve())
    else:
        with tempfile.TemporaryDirectory(prefix='mio-priority-') as tmp:
            verify(args.mio.resolve(), Path(tmp))
