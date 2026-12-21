"""Read physical V2 files at the largest representable geometries on a native host."""
import argparse
import hashlib
import itertools
import struct
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
from geometry.verify import CLASS_COUNT, HEADER_BYTES, Config, LIMIT, vector
from harness import ROOT, run


def largest(producers):
    powers = (1 << n for n in range(20))
    return max((total, caps) for caps in itertools.combinations_with_replacement(powers, CLASS_COUNT)
               if (total := HEADER_BYTES + producers * (64 * (1 + CLASS_COUNT) + 80 * sum(caps))) <= LIMIT)


def digest_file(path):
    checksum = hashlib.sha256()
    with path.open('rb') as stream:
        for chunk in iter(lambda: stream.read(1 << 20), b''):
            checksum.update(chunk)
    return checksum.digest()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--mio', type=Path, required=True)
    mio = parser.parse_args().mio.resolve()
    corpus, outputs, count = hashlib.sha256(), hashlib.sha256(), 0
    with tempfile.TemporaryDirectory(prefix='mio-class-bounds-') as tmp:
        work = Path(tmp)
        witness, path = work / 'witness', work / 'max.mttd'
        run([mio, 'build', HERE.parent / 'classes' / 'witness.mio', '--bunko-root', ROOT / 'bunko', '-o', witness], ROOT)

        def check(name, slot, expected):
            nonlocal count
            mode = 'file' if expected[0] else 'window'
            actual = run([witness, path, mode, str(slot), str(CLASS_COUNT)], work, timeout=30)
            want = ('\n'.join(map(str, expected)) + '\n').encode()
            if actual != want:
                raise ValueError(f'{name}: got {actual!r}, expected {want!r}')
            key = (mode + '/' + name).encode() + b'\0' + struct.pack('<QI', path.stat().st_size, slot)
            corpus.update(key + digest_file(path))
            outputs.update(key + actual)
            count += 1

        for producers in (1, 129):
            total, caps = largest(producers)
            header, _ = vector(Config(producers=producers, budget=LIMIT, caps=caps))
            with path.open('wb') as stream:
                stream.write(header)
                stream.truncate(total)
            slot = producers - 1
            prefix = ['', '', total, total, 'iie', 'hai']
            empty = [1, 0, caps[-1], 0, 0, 0, 0, 0, 0, 0, 0]
            check(f'max-{producers}', slot, [*prefix, *empty, 0, 0])
            with path.open('r+b') as stream:
                stream.seek(total - 1)
                stream.write(b'!')
            check(f'bad-last-byte-{producers}', slot, [*prefix, *empty, 1, 0])
            with path.open('r+b') as stream:
                stream.truncate(total - 1)
            check(f'short-{producers}', slot, ['trace.read_records', 'status=incomplete', 0, 0, 'iie', 'iie'])
            with path.open('r+b') as stream:
                stream.truncate(total + 1)
            check(f'extra-{producers}', slot, ['trace.trailing_bytes', 'status=corrupt', 0, 0, 'iie', 'iie'])
    print(f'cases={count} corpus_sha256={corpus.hexdigest()} output_sha256={outputs.hexdigest()}')


if __name__ == '__main__':
    main()
