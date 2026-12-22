"""Compare the native V2 header codec to independently packed little-endian vectors."""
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
from harness import ROOT, run

DONE = int.from_bytes(b'DONE', 'little')
LIMIT = 64 << 20
MAX = (1 << 63) - 1
HEADER_BYTES = 352
CLASS_COUNT = 5
GOLDENS = {'default': '38db4e375b19fb7a766c47e2e31230ab5b4d8a422bda66c9d3fcb890696cb4f2',
           'maximum-workers': '0d5750d33e9681c670494ea881a682e1ca82ddc198c147b57325e71028cc34d1'}


class Config(NamedTuple):
    producers: int = 1
    budget: int = 16 << 20
    flags: int = 3
    hz: int = 24_000_000
    runtime: str = '2.2.0-dev'
    build: str = 'pure Mio Native AOT'
    sealed: bool = True
    caps: tuple = (128, 128, 64, 64, 64)


def signed(data):
    value = checksum(data[:112] + bytes(16) + data[128:HEADER_BYTES])
    return data[:112] + struct.pack('<Q', value) + data[120:]


def vector(cfg):
    desc = bytearray()
    stride = 64
    fields = []
    for kind, cap in enumerate(cfg.caps, 1):
        fields.extend((cap, stride))
        desc.extend(struct.pack('<4Q', kind, cap, 80, stride))
        stride += 64 + cap * 80
    total = HEADER_BYTES + cfg.producers * stride
    prefix = struct.pack('<8s6Q8s8s16s24s10Q', b'MIOTTD02', 2, total, cfg.producers, HEADER_BYTES, cfg.flags, cfg.hz,
                         b'darwin', b'arm64', cfg.runtime.encode(), cfg.build.encode(), 0, DONE if cfg.sealed else 0,
                         0, cfg.budget, 80, 64, 64, CLASS_COUNT, stride, 0)
    values = [0, cfg.producers, total, stride, cfg.budget, cfg.flags, cfg.hz, cfg.runtime, cfg.build,
              'hai' if cfg.sealed else 'iie', *fields]
    return signed(prefix + desc), ('\n'.join(map(str, values)) + '\n').encode()


def replace(data, at, new):
    return data[:at] + new + data[at + len(new):]


def valid_configs():
    base = Config()
    configs = {'default': base, 'workers': base._replace(producers=129, sealed=False),
            'exact-budget': base._replace(budget=2016, caps=(1, 2, 4, 8, 1), flags=0),
            'maximum-one': base._replace(budget=LIMIT, caps=(16384, 32768, 262144, 524288, 64)),
            'maximum-workers': base._replace(producers=129, budget=LIMIT, caps=(64, 256, 2048, 4096, 1)),
            'full-text': base._replace(runtime='R' * 16, build='~' * 24, hz=MAX)}
    for i in range(12):
        random_bytes = hashlib.sha256(b'valid-geometry' + bytes([i])).digest()
        caps = tuple(1 << (n % 8) for n in random_bytes[:CLASS_COUNT])
        configs[f'random-valid-{i}'] = base._replace(
            caps=caps, flags=random_bytes[CLASS_COUNT] % 4, producers=129 if i % 2 else 1, sealed=bool(i % 3))
    return configs


def damaged_headers(good):
    yield 'v1-magic', signed(replace(good, 0, b'MIOTTD01')), HEADER_BYTES, 2
    yield 'bad-checksum', replace(good, 112, bytes(8)), HEADER_BYTES, 4
    yield 'high-checksum', replace(good, 116, b'\1'), HEADER_BYTES, 4
    for at, value, err in [(8, 3, 3), (16, 36575, 4), (16, 36577, 4), (16, MAX, 4), (24, 2, 4),
                           (24, 1 << 63, 4), (32, 128, 4), (40, 4, 4), (48, 0, 4), (48, 1 << 63, 4),
                           (120, 1, 4), (128, 1, 5), (128, 1 << 55, 5), (136, 36575, 4),
                           (136, LIMIT + 1, 4), (144, 64, 4), (152, 32, 4), (160, 32, 4),
                           (168, 4, 4), (176, 36225, 4), (184, 1, 4)]:
        yield f'field-{at}-{value}', signed(replace(good, at, struct.pack('<Q', value))), HEADER_BYTES, err
    for i in range(CLASS_COUNT):
        base = 192 + 32 * i
        for delta, value in ((0, (i + 1) % CLASS_COUNT + 1), (8, 0), (8, 3), (8, 1 << 62), (16, 72), (24, MAX)):
            yield f'class-{i}-{delta}-{value}', signed(replace(good, base + delta, struct.pack('<Q', value))), HEADER_BYTES, 4
    for at, value in ((56, b'linux\0\0\0'), (71, b'X'), (72, bytes(16)), (85, b'R'), (88, b'\x1f'), (111, b'\x80')):
        yield f'text-{at}', signed(replace(good, at, value)), HEADER_BYTES, 4
    for i in range(40):
        noise = hashlib.shake_256(b'mttd02' + bytes([i])).digest(HEADER_BYTES)
        if i % 2:
            at = 192 + (i // 2) % CLASS_COUNT * 32 + 24  # checksum-valid, randomly malformed class offset
            yield f'random-offset-{i}', signed(replace(good, at, noise[:8])), HEADER_BYTES, 4
        else:
            size = HEADER_BYTES if i % 4 else noise[0]
            yield f'random-input-{i}', noise[:size], size, 2 if size == HEADER_BYTES else 1
    for available, length, err in ((0, 0, 1), (127, 127, 1), (HEADER_BYTES-1, HEADER_BYTES-1, 1), (HEADER_BYTES-1, HEADER_BYTES, 1), (-1, HEADER_BYTES, 4), (HEADER_BYTES+1, HEADER_BYTES, 4)):
        yield f'available-{available}-{length}', good[:length], available, err


def invalid_configs():
    base = Config()
    for key, values in {'producers': (0, 2, MAX), 'budget': (-1, 0, 36575, LIMIT + 1, MAX), 'flags': (-1, 4),
                        'hz': (0, -1), 'runtime': ('', 'x' * 17, 'Mío'), 'build': ('x' * 25, '\t'),
                        'caps': ((), (1, 2, 4), (1,) * 6, (-1, 1, 1, 1, 1), (1, 2, 3, 4, 1), (1 << 62, 1, 1, 1, 1))}.items():
        for i, value in enumerate(values):
            yield f'invalid-{key}-{i}', base._replace(**{key: value})
    yield 'budget-worker-over', base._replace(producers=129, budget=LIMIT, caps=(128, 256, 2048, 4096, 1))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--mio', type=Path, required=True)
    mio = parser.parse_args().mio.resolve()
    corpus, results = hashlib.sha256(), hashlib.sha256()
    count = 0
    with tempfile.TemporaryDirectory(prefix='mio-geometry-') as tmp:
        work = Path(tmp)
        image, path = work / 'witness', work / 'header.bin'
        run([mio, 'build', HERE / 'witness.mio', '--bunko-root', ROOT / 'bunko', '-o', image], ROOT)

        def check(name, inputs, actual, expected):
            nonlocal count
            if actual != expected:
                raise ValueError(f'{name}: got {actual!r}, expected {expected!r}')
            corpus.update(name.encode() + b'\0' + struct.pack('<I', len(inputs)) + inputs)
            results.update(name.encode() + b'\0' + struct.pack('<I', len(actual)) + actual)
            count += 1

        configs = valid_configs()
        good, decoded = vector(configs['default'])
        vectors = [(name, *vector(cfg)) for name, cfg in configs.items()]
        for name, data, _ in vectors:
            if name in GOLDENS and hashlib.sha256(data).hexdigest() != GOLDENS[name]:
                raise ValueError(f'{name}: canonical {HEADER_BYTES}-byte V2 header digest changed')
        decoder = [(name, data, HEADER_BYTES, expected) for name, data, expected in vectors]
        decoder.append(('extra-backing-byte', good + b'Z', HEADER_BYTES+1, decoded))
        decoder.extend((name, data, available, f'{error}\nabsent\n'.encode())
                       for name, data, available, error in damaged_headers(good))
        for name, data, available, expected in decoder:
            path.write_bytes(data)
            actual = run([image, 'decode', path, str(available)], work, timeout=5)
            check('decode-' + name, struct.pack('<q', available) + data, actual, expected)
        for name, cfg in [*configs.items(), *invalid_configs()]:
            args = [*map(str, cfg[:6]), str(int(cfg.sealed)), *map(str, cfg.caps)]
            path.unlink(missing_ok=True)
            actual = run([image, 'encode', path, *args], work, timeout=5)
            expected = f'0\n{HEADER_BYTES}\n'.encode() + vector(cfg)[0] if name in configs else b'4\n0\n'
            check('encode-' + name, '\0'.join(args).encode(), actual + (path.read_bytes() if path.exists() else b''), expected)
    print(f'cases={count} corpus_sha256={corpus.hexdigest()} output_sha256={results.hexdigest()}')


if __name__ == '__main__':
    main()
