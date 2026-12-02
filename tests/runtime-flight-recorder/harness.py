"""Build private emitter witnesses and read their V1 records."""

import shutil
import struct
import subprocess
from pathlib import Path

from format.verify import checksum

ROOT = Path(__file__).resolve().parents[2]


def run(args, cwd, *, status=0, error=b"", preexec_fn=None, timeout=180):
    result = subprocess.run(args, cwd=cwd, capture_output=True, timeout=timeout, preexec_fn=preexec_fn)
    if (result.returncode, result.stderr) != (status, error):
        raise RuntimeError(f"{args}: exit {result.returncode}, stderr {result.stderr!r}, stdout {result.stdout[:512]!r}")
    return result.stdout


def build_private_driver(mio, driver, work, bunko=None):
    bunko = bunko or ROOT / "bunko"
    package = work / "emitter"
    package.mkdir()
    for source in (bunko / "kiso/aot/lower").glob("*.mio"):
        if not source.name.endswith("_test.mio"):
            shutil.copyfile(source, package / source.name)
    shutil.copyfile(driver, package / "main.mio")
    builder = work / "builder"
    run([mio, "build", package, "--bunko-root", bunko, "-o", builder], ROOT)
    return builder


def trace_streams(data, rings, *, flags=0, complete=True):
    if len(data) != 128 + rings * 32832:
        raise ValueError("incorrect file geometry")
    magic, version, size, count, cap, config, hz = struct.unpack_from("<8s6Q", data)
    if (magic, version, size, count, cap, config) != (b"MIOTTD01", 1, len(data), rings, 512, flags) or hz <= 0:
        raise ValueError("unexpected file header")
    digest, seal = struct.unpack_from("<QQ", data, 112)
    if digest != checksum(data[:112]) or seal != (int.from_bytes(b"DONE", "little") if complete else 0):
        raise ValueError("unexpected header checksum or completion seal")
    streams = []
    for slot in range(rings):
        start = 128 + slot * (64 + 64 * cap)
        head, = struct.unpack_from("<Q", data, start)
        streams.append(ring_rows(data, start, head, cap, slot, complete))
    return streams


def ring_rows(data, start, head, cap, slot, complete):
    rows = []
    previous_tick = 0
    for seq in range(max(1, head - cap + 1), head + 1):
        offset = start + 64 + ((seq - 1) % cap) * 64
        actual, tick, actor, kind, value, context, detail, crc = struct.unpack_from("<8Q", data, offset)
        if not complete and seq == head - cap + 1 and actual == head + 1:
            continue  # interrupted while replacing the oldest slot
        if actual != seq or actor % 256 != slot or tick <= 0 or tick < previous_tick:
            raise ValueError(f"invalid sequence, actor or timestamp for record {seq}")
        if crc != checksum(data[offset:offset + 56]):
            raise ValueError(f"invalid checksum for record {seq}")
        rows.append((seq, actor, kind, value, context, detail))
        previous_tick = tick
    return rows


def single_ring(data, *, flags=0, complete=True):
    rows, = trace_streams(data, 1, flags=flags, complete=complete)
    if any(actor for _, actor, *_ in rows):
        raise ValueError("unexpected actor in the main ring")
    return [(seq, kind, value, context, detail) for seq, _, kind, value, context, detail in rows]
