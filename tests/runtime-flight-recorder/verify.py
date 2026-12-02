#!/usr/bin/env python3
"""Independent file and behavior oracle for the Darwin ARM64 recorder."""

import argparse
import os
import select
import struct
import subprocess
import tempfile
import time
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
HEADER, RING_HEADER, ROW, CAP = 128, 64, 64, 512
DONE = int.from_bytes(b"DONE", "little")


def checksum(data):
    state = 2166136261
    for (word,) in struct.iter_unpack("<I", data):
        state = (state * 65599 + word) & 0xFFFFFFFF
    return state


def decode(path, *, complete=True):
    data = path.read_bytes()
    magic, version, size, rings, cap, flags, hz = struct.unpack_from("<8s6Q", data)
    assert magic == b"MIOTTD01" and version == 1 and cap == CAP
    assert flags in (0, 1, 2, 3) and hz > 0 and rings in (1, 129)
    assert len(data) == size == HEADER + rings * (RING_HEADER + CAP * ROW)
    digest, seal = struct.unpack_from("<2Q", data, 112)
    assert digest == checksum(data[:112]) and seal == (DONE if complete else 0)
    assert path.stat().st_mode & 0o777 == 0o600
    seen, overwritten = [], 0
    for stream in range(rings):
        offset = HEADER + stream * (RING_HEADER + CAP * ROW)
        (head,) = struct.unpack_from("<Q", data, offset)
        assert head < 2**52
        overwritten += max(0, head - CAP)
        last_tick = 0
        for seq in range(max(1, head - CAP + 1), head + 1):
            start = offset + RING_HEADER + ((seq - 1) % CAP) * ROW
            row = data[start:start + ROW]
            sequence, tick, tid, kind, payload, context, detail, check = struct.unpack("<8Q", row)
            if not complete and seq <= head - CAP + 1 and sequence == head + 1:
                continue  # killed during the next overwrite, before committing its head
            assert sequence == seq and check == checksum(row[:56]), (stream, seq, sequence)
            assert tick >= last_tick and tid % 256 == stream and 1 <= kind <= 26
            last_tick = tick
            seen.append((stream, tid, kind, seq, payload, context, detail))
    return seen, overwritten


def cli(mio, *args, cwd=ROOT, status=0, timeout=60):
    result = subprocess.run([str(mio), *map(str, args)], cwd=cwd, text=True,
                            capture_output=True, timeout=timeout, env=dict(os.environ, MIO_LANG="en-US"))
    assert result.returncode == status, (args, result.returncode, result.stdout, result.stderr)
    return result


def stats(output):
    return dict(line.split("=", 1) for line in output.splitlines() if "=" in line and " " not in line.split("=", 1)[0])


def build(mio, source, output, *flags):
    cli(mio, "build", "--bunko-root", ROOT / "bunko", source, "-o", output, *flags)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--mio", type=Path, required=True)
    args = parser.parse_args()
    mio = args.mio.resolve()
    with tempfile.TemporaryDirectory(prefix="mio-flight-recorder-") as scratch:
        work = Path(scratch)
        scalar = work / "scalar.mio"
        scalar.write_text("chant(42);\n")
        run = cli(mio, "run", "--record", "--bunko-root", ROOT / "bunko", scalar, cwd=work)
        assert run.stdout == "42\n"
        (file,) = work.glob("runtime-*.mttd")
        assert file.name in run.stderr
        rows, dropped = decode(file)
        assert [row[2] for row in rows] == [1, 2] and dropped == 0
        assert stats(cli(mio, "trace", "stats", file).stdout)["events"] == "2"
        assert stats(cli(mio, "trace", "check", file).stdout)["confirmed"] == "0"

        localized_help = cli(mio, "--lang=ja-JP", "help", "trace").stdout
        localized_usage = cli(mio, "--lang=ja-JP", "trace", "unknown", file, status=2).stdout
        assert localized_usage == localized_help and "使用方法" in localized_help and "mio trace <inspect|" in localized_help
        missing = cli(mio, "--lang=zh-CN", "run", "--record=", scalar, status=2)
        assert "E_TRACE 缺少输出路径" in missing.stderr
        unopened = cli(mio, "--lang=ja-JP", "trace", "inspect", work / "missing.mttd", status=1)
        assert "E_TRACE トレースを開けません" in unopened.stdout
        occupied = cli(mio, "--lang=zh-CN", "run", f"--record={file}", scalar, status=74)
        assert "Mio 记录输出" in occupied.stderr and "E_TRACE 无法初始化录制" in occupied.stderr

        original = file.read_bytes()
        cli(mio, "run", f"--record={file}", scalar, status=74)
        assert file.read_bytes() == original
        link = work / "link.mttd"
        link.symlink_to(file)
        cli(mio, "run", f"--record={link}", scalar, status=74)
        assert file.read_bytes() == original
        cli(mio, "run", "--record=", scalar, status=2)
        cli(mio, "run", "--target=linux-arm64", "--record", scalar, status=2)
        memory = work / "memory"
        build(mio, scalar, memory, "--record-memory")
        assert cli(memory).stdout == "42\n" and list(work.glob("runtime-*.mttd")) == [file]

        negative = {
            "record": (HEADER + RING_HEADER + 32, "corrupt"),
            "head": (HEADER, "corrupt"),
            "header": (48, "corrupt"),
            "new-version": (8, "unsupported trace version"),
            "completion": (120, "corrupt"),
        }
        for name, (at, problem) in negative.items():
            damaged = bytearray(original)
            damaged[at] ^= 1
            path = work / f"{name}.mttd"
            path.write_bytes(damaged)
            assert problem in cli(mio, "trace", "inspect", path, status=1).stdout
        truncated = work / "truncated.mttd"
        for size in (16, HEADER + RING_HEADER + 38, len(original) - 1):
            truncated.write_bytes(original[:size])
            assert "incomplete" in cli(mio, "trace", "stats", truncated, status=1).stdout
        truncated.write_bytes(original + b"x")
        assert "unexpected trailing bytes" in cli(mio, "trace", "inspect", truncated, status=1).stdout
        impossible = bytearray(original)
        at = HEADER + RING_HEADER
        struct.pack_into("<Q", impossible, at + 24, 17)  # THREAD_CREATE on main
        struct.pack_into("<Q", impossible, at + 56, checksum(impossible[at:at + 56]))
        # Retain a valid PROCESS_START and place the impossible transition in a third slot.
        third = at + 2 * ROW
        impossible[third:third + ROW] = impossible[at:at + ROW]
        impossible[at:at + ROW] = original[at:at + ROW]
        struct.pack_into("<Q", impossible, HEADER, 3)
        struct.pack_into("<2Q", impossible, third, 3, 2**60)
        struct.pack_into("<Q", impossible, third + 56, checksum(impossible[third:third + 56]))
        truncated.write_bytes(impossible)
        assert stats(cli(mio, "trace", "check", truncated, status=1).stdout)["confirmed"] == "1"

        expanded = work / "expand.mio"
        expanded.write_text('yobu "kiso/array";\nkaku values = array.make[int64](20000, 5);\nchant(values[19999]);\n')
        expanded_trace = work / "expand.mttd"
        assert cli(mio, "run", f"--record={expanded_trace}", expanded).stdout == "5\n"
        rows, _ = decode(expanded_trace)
        assert any(r[2] == 23 and r[4] >= 160000 for r in rows)

        # This request exceeds the runtime envelope before mapping any array.
        oom = work / "oom.mio"
        oom.write_text('yobu "kiso/array";\nkaku values = array.make[int64](200000000, 0);\nchant(len(values));\n')
        oom_trace = work / "oom.mttd"
        cli(mio, "run", f"--record={oom_trace}", oom, status=2)
        rows, _ = decode(oom_trace, complete=False)
        assert [r[2] for r in rows] == [1, 26]

        wrap = work / "wrap.mio"
        wrap.write_text("""
kaku i = 0; kaku total = 0;
aida (i < 1200) { kaku cell = [i]; total = total + cell[0]; i = i + 1; }
chant(total);
""")
        wrap_path = work / "wrap.mttd"
        assert cli(mio, "run", f"--record={wrap_path}", wrap, "--gc-stress").stdout == "719400\n"
        rows, overwritten = decode(wrap_path)
        observed = stats(cli(mio, "trace", "stats", wrap_path).stdout)
        assert len(rows) == CAP and int(observed["dropped"]) == overwritten > 0
        check = stats(cli(mio, "trace", "check", wrap_path).stdout)
        assert int(check["insufficient"]) > 0 and int(check["confirmed"]) == 0
        assert "GC_SWEEP_END" in cli(mio, "trace", "gc", wrap_path).stdout

        witnesses = (
            ("basic", "hai\n7\n500500\n2001000\n4501500\n", ("THREAD_EXIT", "EPOCH_ENTER", "GC_START", "ALLOC")),
            ("channel_mpmc", "600\n1379100\n", ("THREAD_EXIT", "WAIT", "WAKE")),
        )
        for name, expected, kinds in witnesses:
            source = ROOT / f"tests/threads/{name}.mio"
            target = work / f"{name}.mttd"
            image = work / name
            build(mio, source, image, "--gc-stress", f"--record={target}")
            for _ in range(2):
                assert cli(image, timeout=90).stdout == expected
                rows, overwritten = decode(target)
                reported = stats(cli(mio, "trace", "stats", target).stdout)
                assert len({r[0] for r in rows}) >= 3 and int(reported["dropped"]) == overwritten
                assert all(int(reported[kind]) > 0 for kind in kinds), reported
                assert stats(cli(mio, "trace", "check", target).stdout)["confirmed"] == "0"
                assert "THREAD_EXIT" in cli(mio, "trace", "scheduler", target).stdout
                target.unlink()

        lifecycle = work / "reuse.mio"
        lifecycle.write_text("""
yobu "mio/thread/runtime";
waza worker() -> int64 { kaesu 7; }
kaku i = 0; kaku result = 0;
aida (i < 4) { result = result + runtime.join(runtime.start(worker)); i = i + 1; }
chant(result);
""")
        reuse = work / "reuse.mttd"
        assert cli(mio, "run", f"--record={reuse}", lifecycle).stdout == "28\n"
        rows, dropped = decode(reuse)
        assert dropped == 0 and [r[1] for r in rows if r[2] == 17] == [1, 257, 513, 769]

        active = work / "active.mttd"
        result = cli(mio, "run", f"--record={active}", ROOT / "tests/threads/shutdown_active.mio")
        assert result.stdout == "199990000\nhai\n"
        assert stats(cli(mio, "trace", "inspect", active, status=1).stdout)["status"] == "incomplete"

        long_source = work / "long.mio"
        long_source.write_text("""
yobu "kiso/os";
kaku i = 0; kaku sum = 0; kaku end = os.monotonic_ms() + 4000;
chant("ready");
aida (os.monotonic_ms() < end) {
    kaku cell = [i]; sum = sum + cell[0]; i = i + 1;
}
chant(i > 512 && sum > 0);
""")
        long_path = work / "long.mttd"
        long_image = work / "long"
        build(mio, long_source, long_image, f"--record={long_path}")
        with subprocess.Popen([long_image], stdout=subprocess.PIPE) as child:
            try:
                assert select.select([child.stdout], [], [], 15)[0] and child.stdout.readline() == b"ready\n"
                time.sleep(2.2)  # crosses two periodic flush intervals
                assert child.poll() is None
            finally:
                if child.poll() is None:
                    child.kill()
                child.wait(timeout=10)
        observed = stats(cli(mio, "trace", "inspect", long_path, status=1).stdout)
        assert observed["status"] == "incomplete" and int(observed["events"]) > 0 and int(observed["dropped"]) > 0
        long_path.unlink()
        assert cli(long_image, timeout=15).stdout == "ready\nhai\n"
        assert decode(long_path)[1] > 0

    print("flight recorder native and byte-level checks passed")


if __name__ == "__main__":
    main()
