#!/usr/bin/env python3
"""Exercise the shipped Darwin ARM64 recorder, including a killed native producer."""

import argparse
import os
import platform
import resource
import signal
import struct
import subprocess
import tempfile
import time
from pathlib import Path

from harness import ROOT, checksum, trace_streams


def require(condition, message):
    if not condition:
        raise ValueError(message)


def limits():
    for limit, bound in ((resource.RLIMIT_CPU, 60), (resource.RLIMIT_FSIZE, 32 << 20), (resource.RLIMIT_CORE, 0)):
        current = [n for n in resource.getrlimit(limit) if n != resource.RLIM_INFINITY]
        value = min([bound, *current])
        resource.setrlimit(limit, (value, value))


def terminate(child):
    try:
        os.killpg(child.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    child.wait(timeout=5)


def invoke(command, work, status=0, timeout=70):
    env = dict(os.environ, MIO_LANG="en-US", MIO_BUNKO=str(ROOT / "bunko"))
    with tempfile.TemporaryFile() as stdout, tempfile.TemporaryFile() as stderr:
        with subprocess.Popen(command, cwd=work, stdout=stdout, stderr=stderr, env=env,
                              start_new_session=True, preexec_fn=limits) as child:
            try:
                code = child.wait(timeout=timeout)
            finally:
                if child.poll() is None:
                    terminate(child)
        for f in (stdout, stderr):
            require(f.tell() <= 2 << 20, f"excessive output from {command}")
            f.seek(0)
        out, err = stdout.read().decode(), stderr.read().decode()
    require(code == status, f"{command}: exit {code}, expected {status}; {err[-500:]} {out[-500:]}")
    return out, err


def fields(out):
    return dict(line.split("=", 1) for line in out.splitlines() if "=" in line and " " not in line.split("=", 1)[0])


def decode(path, rings=1, flags=0, complete=True):
    require(path.stat().st_size == 128 + rings * 32832 and path.stat().st_mode & 0o777 == 0o600, "file size or mode")
    data = path.read_bytes()
    heads = [struct.unpack_from("<Q", data, 128 + slot * 32832)[0] for slot in range(rings)]
    require(max(heads) < 2**52, "invalid producer sequence")
    streams = trace_streams(data, rings, flags=flags, complete=complete)
    rows = [(slot, actor, kind, seq, value, ctx, detail) for slot, stream in enumerate(streams)
            for seq, actor, kind, value, ctx, detail in stream]
    require(all(1 <= r[2] <= 26 and (r[0] != 0 or r[1] == 0) for r in rows), "invalid event identity")
    return rows, sum(max(0, head - 512) for head in heads)


def interruption(mio, work):
    source, image, path = (work / name for name in ("long.mio", "long", "long.mttd"))
    source.write_text('''yobu "kiso/os";
kaku i = 0; kaku sum = 0; kaku end = os.monotonic_ms() + 4500;
chant("ready");
aida (os.monotonic_ms() < end) {
    kaku cell = [i]; sum = sum + cell[0]; i = i + 1;
}
chant(i > 512 && sum > 0);
''')
    invoke([mio, "build", source, "-o", image, "--record=" + str(path)], work)
    with tempfile.TemporaryFile() as stdout, tempfile.TemporaryFile() as stderr:
        with subprocess.Popen([image], cwd=work, stdout=stdout, stderr=stderr,
                              start_new_session=True, preexec_fn=limits) as child:
            try:
                start = time.monotonic()
                ready_at = None
                peak_kib = 0
                while ready_at is None or time.monotonic() - ready_at < 2.2:
                    require(child.poll() is None and time.monotonic() - start < 10, "producer stopped before kill boundary")
                    sample = subprocess.check_output(["/bin/ps", "-o", "rss=", "-p", str(child.pid)], timeout=2)
                    peak_kib = max(peak_kib, int(sample.strip()))
                    require(peak_kib <= 512 * 1024, "producer exceeded 512 MiB resident budget")
                    if ready_at is None and os.pread(stdout.fileno(), 6, 0) == b"ready\n":
                        ready_at = time.monotonic()
                    time.sleep(0.1)
                # Cross two periodic writer intervals with the producer still running.
                require(child.poll() is None, "producer exited before SIGKILL")
            finally:
                terminate(child)
            require(child.returncode == -signal.SIGKILL and stderr.tell() == 0, "wanted signal termination")
    rows, dropped = decode(path, complete=False)
    report = fields(invoke([mio, "trace", "inspect", path], work, 1)[0])
    require(report["status"] == "incomplete" and report["history"] == "partial", "killed file appeared complete")
    require(int(report["events"]) == len(rows) > 0 and int(report["dropped"]) == dropped > 0, "killed prefix accounting")
    path.unlink()
    require(invoke([image], work, timeout=12) == ("ready\nhai\n", ""), "same image normal exit")
    require(decode(path)[1] > 0, "normal exit did not seal a wrapped ring")
    print(f"SIGKILL retained={len(rows)} dropped={dropped} seal=0 sampled_peak_kib={peak_kib}")


def damaged_files(cli, work, original):
    damaged = work / "damaged.mttd"
    for at, problem in ((224, "status=corrupt"), (128, "status=corrupt"), (48, "status=corrupt"),
                        (8, "unsupported trace version"), (120, "status=corrupt")):
        data = bytearray(original)
        data[at] ^= 1
        damaged.write_bytes(data)
        require(problem in cli("trace", "inspect", damaged, status=1)[0], f"missed corruption at {at}")
    for size in (16, 128 + 64 + 38, len(original) - 1):
        damaged.write_bytes(original[:size])
        require("status=incomplete" in cli("trace", "stats", damaged, status=1)[0], f"missed truncation at {size}")
    damaged.write_bytes(original + b"x")
    require("unexpected trailing bytes" in cli("trace", "inspect", damaged, status=1)[0], "trailing bytes")
    data = bytearray(original)
    # Insert a checksummed THREAD_CREATE on main between START and END. The envelope is still intact.
    start, end, third = 192, 256, 320
    data[third:third + 64] = original[end:end + 64]
    struct.pack_into("<Q", data, 128, 3)
    struct.pack_into("<Q", data, end + 24, 17)
    struct.pack_into("<Q", data, third, 3)
    for at in (end, third):
        struct.pack_into("<Q", data, at + 56, checksum(data[at:at + 56]))
    require(data[start:start + 64] == original[start:start + 64], "fixture lost PROCESS_START")
    damaged.write_bytes(data)
    report = fields(cli("trace", "check", damaged, status=1)[0])
    require(report["confirmed"] == "1" and report["invalid_records_or_metadata"] == "0", "transition was not isolated")


def concurrent(cli, work):
    for name, output, kinds in (
        ("basic", "hai\n7\n500500\n2001000\n4501500\n", ("THREAD_EXIT", "EPOCH_ENTER", "GC_START", "ALLOC")),
        ("channel_mpmc", "600\n1379100\n", ("THREAD_EXIT", "WAIT", "WAKE")),
    ):
        image, trace = work / name, work / (name + ".mttd")
        cli("build", ROOT / "tests/threads" / (name + ".mio"), "-o", image, "--gc-stress", "--record=" + str(trace))
        for repeat in range(2):
            require(invoke([image], work) == (output, ""), f"{name}/{repeat} program output")
            rows, dropped = decode(trace, 129, 1)
            stats = fields(cli("trace", "stats", trace)[0])
            require(len({r[0] for r in rows}) >= 3 and int(stats["dropped"]) == dropped, "worker stream accounting")
            require(all(int(stats[k]) > 0 for k in kinds), f"{name} coverage")
            require(fields(cli("trace", "check", trace)[0])["confirmed"] == "0", f"{name} contradictory transitions")
            require("THREAD_EXIT" in cli("trace", "scheduler", trace)[0], "missing worker exit listing")
            trace.unlink()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mio", required=True, type=Path)
    mio = parser.parse_args().mio.resolve()
    if (platform.system(), platform.machine()) != ("Darwin", "arm64"):
        parser.error("Darwin ARM64 native host required")
    with tempfile.TemporaryDirectory(prefix="mio-recorder-e2e-") as tmp:
        work = Path(tmp)

        def cli(*args, status=0):
            return invoke([mio, *args], work, status)

        scalar = work / "scalar.mio"
        scalar.write_text("chant(42);\n")
        out, err = cli("run", "--record", scalar)
        file, = work.glob("runtime-*.mttd")
        require(out == "42\n" and file.name in err, "default recorded run")
        rows, dropped = decode(file)
        require([r[2] for r in rows] == [1, 2] and dropped == 0, "scalar lifetime")
        require(fields(cli("trace", "stats", file)[0])["events"] == "2", "scalar statistics")
        require(fields(cli("trace", "check", file)[0])["confirmed"] == "0", "scalar protocol")
        help_page = cli("--lang=ja-JP", "help", "trace")[0]
        require("使用方法" in help_page and help_page == cli("--lang=ja-JP", "trace", "unknown", file, status=2)[0], "localized usage")
        require("E_TRACE 缺少输出路径" in cli("--lang=zh-CN", "run", "--record=", scalar, status=2)[1], "localized missing path")
        require("E_TRACE トレースを開けません" in cli("--lang=ja-JP", "trace", "inspect", work / "absent", status=1)[0], "localized open failure")
        original = file.read_bytes()
        out, err = cli("--lang=zh-CN", "run", "--record=" + str(file), scalar, status=74)
        require(not out and "Mio 记录输出" in err and "E_TRACE 无法初始化录制" in err, "exclusive file diagnostics")
        link = work / "link.mttd"
        link.symlink_to(file)
        cli("run", "--record=" + str(link), scalar, status=74)
        require(file.read_bytes() == original and link.is_symlink(), "exclusive open changed an existing file")
        cli("run", "--target=linux-arm64", "--record", scalar, status=2)
        cli("build", "--record-memory", scalar, "-o", work / "memory")
        require(invoke([work / "memory"], work) == ("42\n", "") and list(work.glob("runtime-*.mttd")) == [file], "anonymous recorder")
        damaged_files(cli, work, original)

        for count, name, expected in ((20000, "expand", "5\n"), (200000000, "oom", "")):
            source, trace = work / (name + ".mio"), work / (name + ".mttd")
            source.write_text(f'yobu "kiso/array";\nkaku a=array.make[int64]({count},5);\nchant(a[19999]);\n')
            ok = name == "expand"
            require(cli("run", "--record=" + str(trace), source, status=0 if ok else 2)[0] == expected, name)
            rows, _ = decode(trace, complete=ok)
            if ok:
                require(any(r[2] == 23 and r[4] >= 160000 for r in rows), "large-object mapping")
            else:
                require([r[2] for r in rows] == [1, 26], "logical size exceeded before mapping")

        wrap, trace = work / "wrap.mio", work / "wrap.mttd"
        wrap.write_text("kaku i=0; kaku sum=0; aida(i<1200){ kaku cell=[i]; sum=sum+cell[0]; i=i+1; } chant(sum);\n")
        require(cli("run", "--record=" + str(trace), wrap, "--gc-stress")[0] == "719400\n", "wrapped program")
        rows, dropped = decode(trace, flags=1)
        stats = fields(cli("trace", "stats", trace)[0])
        require(len(rows) == 512 and int(stats["dropped"]) == dropped > 0 and stats["history"] == "lossy", "wrap accounting")
        check = fields(cli("trace", "check", trace)[0])
        require(int(check["insufficient"]) > 0 and check["confirmed"] == "0", "wrapped evidence")
        require("GC_SWEEP_END" in cli("trace", "gc", trace)[0], "collector listing")
        concurrent(cli, work)
        trace = work / "reuse.mttd"
        source = ROOT / "tests/runtime-flight-recorder/threads/reuse.mio"
        require(cli("run", "--record=" + str(trace), source)[0] == "1\n7\n257\n7\n513\n7\n769\n7\n", "joined handles")
        rows, dropped = decode(trace, 129)
        require(dropped == 0 and [r[1] for r in rows if r[2] == 17] == [1, 257, 513, 769], "generation sequence")
        trace = work / "active.mttd"
        require(cli("run", "--record=" + str(trace), ROOT / "tests/threads/shutdown_active.mio")[0] == "199990000\nhai\n", "active shutdown")
        rows, _ = decode(trace, 129, complete=False)
        require(any(r[0] > 0 for r in rows) and fields(cli("trace", "inspect", trace, status=1)[0])["status"] == "incomplete", "live producer at exit")
        interruption(mio, work)
    print("flight recorder native and byte-level checks passed")


if __name__ == "__main__":
    main()
