"""Check the V1 seal at process death and both real final MS_SYNC failure paths."""
import argparse
from pathlib import Path
import platform
import shutil
import struct
import sys
import tempfile

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
from harness import ROOT, build_private_driver, run, single_ring
from publication.verify import kill_at_stop, limits, require

DONE = int.from_bytes(b'DONE', 'little')
ERROR = b'E_TRACE_SYNC could not synchronize the trace file\n'
FULL = (1, 0, 0, 0, 32960, 16)
HEADER = (2, DONE, 0, 0, 128, 16)
CASES = {'control': (DONE, []), 'aligned': (DONE, [FULL, HEADER]),
         'kill-full': (0, []), 'kill-done': (DONE, []), 'kill-header': (DONE, []),
         'fail-full': (0, [(1, 0, 22, 1, 32960, 16)]),
         'fail-header': (0, [FULL, (2, DONE, 22, 1, 128, 16), (3, 0, 0, 0, 128, 16)])}


def private_builder(mio, work, bunko):
    copied = work / 'bunko'
    shutil.copytree(bunko, copied, ignore=shutil.ignore_patterns('*_test.mio'))
    lower = copied / 'kiso/aot/lower/flight_recorder.mio'
    text = lower.read_text()
    call = 'wr_num(code, 2, 16); // MS_SYNC\n    trace_syscall(code, 65);'
    seal = 'wr_num(code, 10, mttd.completed);\n    emit(code, arm64.stlr_x(10, 9));'
    require(text.count(call) == 1 and text.count(seal) == 1, 'expected the final MS_SYNC helper and DONE store')
    text = text.replace(call, call.replace('trace_syscall', 'kaku stage = probe_stage(code);\n'
                        '    probe_sync_argument(code, stage);\n    trace_syscall') + '\n    probe_sync_return(code, patches, stage);')
    lower.write_text(text.replace(seal, seal + '\n    moshi (mode(code, "kill-done")) { arm64.assembler_b(code, "probe_stop"); }'))
    return build_private_driver(mio, HERE / 'driver.mio', work, copied)


def check_case(mio, builder, directory, mode, seal, expected):
    directory.mkdir()
    image, path = directory / 'probe', directory / 'capture.mttd'
    run([builder, mode, image], directory, timeout=20)
    run(['codesign', '--verify', '--strict', image], directory, timeout=10)
    if mode.startswith('kill-'):
        kill_at_stop(image, directory)
    else:
        failed = mode.startswith('fail-')
        out = run([image], directory, status=74 if failed else 0, error=ERROR if failed else b'', preexec_fn=limits, timeout=8)
        # Darwin carry is NZCV bit 29; x0 contains the actual errno on failure.
        receipts = [(stage, observed, rc, nzcv >> 29 & 1, size, flags)
                    for stage, observed, rc, nzcv, size, flags in struct.iter_unpack('<6Q', out)]
        require(receipts == expected, f'{mode}: unexpected MS_SYNC receipts {receipts}')
    data = path.read_bytes()
    require(struct.unpack_from('<3Q', data, 120) == (seal, 3, 0), f'{mode}: seal/head/cycle')
    rows = [(1, 1, 0, 0, 0), (2, 12, 96, 0, 102), (3, 2, 0, 0, 0)]
    require(single_ring(data, complete=bool(seal)) == rows and not any(data[384:]), f'{mode}: stored events')
    for verb in ('inspect', 'check'):
        output = run([mio, '--lang=en-US', 'trace', verb, path], directory, status=0 if seal else 1, timeout=8)
        fields = dict(line.split('=', 1) for line in output.decode().splitlines())
        wanted = dict(status='complete' if seal else 'incomplete', events='3', missing_records='0', invalid_records_or_metadata='0')
        if verb == 'check':
            wanted['confirmed'] = '0'
        require(all(fields[k] == v for k, v in wanted.items()), f'{mode}/{verb}: {fields}')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--mio', type=Path, required=True)
    mio = parser.parse_args().mio.resolve()
    require((platform.system(), platform.machine()) == ('Darwin', 'arm64'), 'Darwin ARM64 host required')
    with tempfile.TemporaryDirectory(prefix='mio-seal-') as tmp:
        work = Path(tmp)
        builder = private_builder(mio, work, ROOT / 'bunko')
        for mode, (seal, expected) in CASES.items():
            check_case(mio, builder, work / mode, mode, seal, expected)
    print('two normal closes, three SIGKILL seal boundaries and two MS_SYNC rollback paths verified')


if __name__ == '__main__':
    main()
