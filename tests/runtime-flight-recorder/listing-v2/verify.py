"""Check every line of large V2 scheduler and protocol listings from the public CLI."""
import argparse
import hashlib
import os
import struct
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
from format.verify import checksum
from geometry.verify import HEADER_BYTES, Config, vector


def sample(mode, count):
    cls = 4 if mode == 'scheduler' else 3
    caps = [2, 1, 1, 1, 1]
    caps[cls - 1] = count
    header, _ = vector(Config(caps=tuple(caps)))
    total = struct.unpack_from('<Q', header, 16)[0]
    data = bytearray(total)
    data[:HEADER_BYTES] = header
    struct.pack_into('<Q', data, HEADER_BYTES, count + 2)
    meta = [HEADER_BYTES + struct.unpack_from('<Q', header, 216 + 32*i)[0] for i in range(len(caps))]

    def write(c, seq, prod, kind, site):
        row = struct.pack('<9Q', seq, prod*10, 0, kind, 0, 0, 0, prod, site)
        at = meta[c - 1] + 64 + 80*(seq - 1)
        data[at:at + 80] = row + struct.pack('<Q', checksum(row))

    struct.pack_into('<4Q', data, meta[0], 2, 0, 0, count+2)
    struct.pack_into('<4Q', data, meta[cls - 1], count, 0, 0, count+1)
    write(1, 1, 1, 1, 0)
    write(1, 2, count + 2, 2, 0)
    for seq in range(1, count+1):
        kind = (21 if seq % 2 else 22) if mode == 'scheduler' else 25
        write(cls, seq, seq+1, kind, 10000+seq)
    return data


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--mio', type=Path, required=True)
    mio = parser.parse_args().mio.resolve()
    corpus, results = hashlib.sha256(), hashlib.sha256()
    with tempfile.TemporaryDirectory(prefix='mio-v2-listings-') as tmp:
        path = Path(tmp) / 'many.mttd'
        for mode, count, status in [('scheduler', 8192, 0), ('check', 4096, 1)]:
            data = sample(mode, count)
            path.write_bytes(data)
            with tempfile.TemporaryFile() as output:
                proc = subprocess.run([mio, '--color=never', '--lang=en-US', 'trace', mode, path], stdout=output,
                                      stderr=subprocess.PIPE, timeout=30, env={**os.environ, 'COLUMNS':'100'})
                if proc.returncode != status or proc.stderr or not 250000 < output.tell() < 2 << 20:
                    raise ValueError(f'{mode}: exit {proc.returncode}, {output.tell()} bytes, stderr {proc.stderr[:200]!r}')
                output.seek(0)
                raw = output.read()
            lines = raw.decode('ascii').splitlines()
            if not raw.endswith(b'\n') or len(lines) <= count:
                raise ValueError(f'{mode}: incomplete listing')
            for i in range(1, count+1):
                name = ('WAIT' if i % 2 else 'WAKE') if mode == 'scheduler' else 'confirmed_transition'
                cls = 'wait' if mode == 'scheduler' else 'lock'
                kind = '' if mode == 'scheduler' else ' kind=25'
                want = (f'{name} stream=0 thread=0 class={cls} class_seq={i} producer_seq={i+1} '
                        f'ticks={(i+1)*10}{kind} value=0 context=0 detail=0 site_id={10000+i}')
                if lines[i-1] != want:
                    raise ValueError(f'{mode} row {i}: {lines[i-1]!r}')
            summary = dict(line.split('=', 1) for line in lines[count:])
            expected = dict(status='complete', history='intact', events=str(count+2), invalid_records_or_metadata='0')
            if mode == 'check':
                expected.update(confirmed=str(count), possible='0', insufficient='0')
            if any(summary.get(k) != v for k, v in expected.items()):
                raise ValueError(f'{mode}: incomplete or inconsistent summary')
            key = mode.encode() + b'\0'
            corpus.update(key + data)
            results.update(key + bytes([status]) + raw)
    print(f'cases=2 corpus_sha256={corpus.hexdigest()} output_sha256={results.hexdigest()}')


if __name__ == '__main__':
    main()
