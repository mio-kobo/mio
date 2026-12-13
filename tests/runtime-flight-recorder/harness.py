"""Build private emitter witnesses and read their single-producer V1 records."""

import shutil
import struct
import subprocess
from pathlib import Path

from format.verify import checksum

ROOT = Path(__file__).resolve().parents[2]


def run(args, cwd, *, status=0, error=b"", preexec_fn=None):
    result = subprocess.run(args, cwd=cwd, capture_output=True, timeout=180, preexec_fn=preexec_fn)
    if (result.returncode, result.stderr) != (status, error):
        raise RuntimeError(f"{args}: exit {result.returncode}, stderr {result.stderr!r}, stdout {result.stdout[:512]!r}")
    return result.stdout


def build_private_driver(mio, driver, work):
    package = work / "emitter"
    package.mkdir()
    for source in (ROOT / "bunko/kiso/aot/lower").glob("*.mio"):
        if not source.name.endswith("_test.mio"):
            shutil.copyfile(source, package / source.name)
    shutil.copyfile(driver, package / "main.mio")
    builder = work / "builder"
    run([mio, "build", package, "--bunko-root", ROOT / "bunko", "-o", builder], ROOT)
    return builder


def single_ring(data, *, flags=0, complete=True):
    if len(data) != 32960:
        raise ValueError("incorrect file geometry")
    magic, version, size, rings, cap, config, hz = struct.unpack_from("<8s6Q", data)
    if (magic, version, size, rings, cap, config) != (b"MIOTTD01", 1, len(data), 1, 512, flags) or hz <= 0:
        raise ValueError("unexpected file header")
    digest, seal, head = struct.unpack_from("<QQQ", data, 112)
    if digest != checksum(data[:112]) or seal != (int.from_bytes(b"DONE", "little") if complete else 0):
        raise ValueError("unexpected header checksum or completion seal")
    rows = []
    previous_tick = 0
    for seq in range(max(1, head - cap + 1), head + 1):
        offset = 192 + ((seq - 1) % cap) * 64
        actual, tick, actor, kind, value, context, detail, crc = struct.unpack_from("<8Q", data, offset)
        if actual != seq or actor != 0 or tick <= 0 or tick < previous_tick:
            raise ValueError(f"invalid sequence, actor or timestamp for record {seq}")
        if crc != checksum(data[offset:offset + 56]):
            raise ValueError(f"invalid checksum for record {seq}")
        rows.append((seq, kind, value, context, detail))
        previous_tick = tick
    return rows
