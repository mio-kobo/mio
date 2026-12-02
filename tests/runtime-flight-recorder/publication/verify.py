"""Kill signed Darwin probes at publication boundaries and compare the committed prefix with its seed."""

import argparse
import os
from pathlib import Path
import platform
import resource
import select
import signal
import struct
import subprocess
import sys
import tempfile
import time

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
from harness import ROOT, build_private_driver, checksum, ring_rows, run, single_ring
from records.verify import CAPACITY, MAX_SEQ, RING, offset


def require(condition, message):
    if not condition:
        raise ValueError(message)


def seed_ring(head, worker=False):
    ring = bytearray(RING)
    struct.pack_into("<2Q", ring, 0, head, max(0, head - 1024))  # previous GC cycle outside the retained window
    for seq in range(head - CAPACITY + 1, head + 1):
        at = offset(0, seq) - 128
        kind = 18 if worker and seq == head else 1 if seq == 1 else 12
        body = struct.pack("<7Q", seq, seq - head + CAPACITY, int(worker), kind, 32 if kind == 12 else 0, 0, 0)
        ring[at:at + 64] = body + struct.pack("<Q", checksum(body))
    return ring


def limits():
    for kind, cap in ((resource.RLIMIT_CPU, 5), (resource.RLIMIT_FSIZE, 16 << 20), (resource.RLIMIT_CORE, 0)):
        bound = min([cap, *(n for n in resource.getrlimit(kind) if n != resource.RLIM_INFINITY)])
        resource.setrlimit(kind, (bound, bound))


def kill_at_stop(image, work):
    with subprocess.Popen([image], cwd=work, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          start_new_session=True, preexec_fn=limits) as child:
        try:
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                pid, status = os.waitpid(child.pid, os.WUNTRACED | os.WNOHANG)
                if pid:
                    if not os.WIFSTOPPED(status):
                        child.returncode = os.waitstatus_to_exitcode(status)
                        raise RuntimeError(f"probe exited before its publication stop: {child.returncode}")
                    require(os.WSTOPSIG(status) == signal.SIGSTOP, "unexpected stop signal")
                    break
                time.sleep(0.01)
            else:
                raise TimeoutError("producer did not reach its publication stop")
        finally:
            if child.returncode is None:
                os.killpg(child.pid, signal.SIGKILL)
                stdout, stderr = child.communicate(timeout=5)
        require(child.returncode == -signal.SIGKILL and not (stdout or stderr), "producer was not killed cleanly")


def inspect(mio, path, head, retained, missing, complete):
    output = run([mio, "--lang=en-US", "trace", "inspect", path], path.parent, status=0 if complete else 1, timeout=10)
    fields = dict(line.split("=", 1) for line in output.decode().splitlines())
    wanted = {"status": "complete" if complete else "incomplete", "history": "lossy" if complete else "partial",
              "events": str(retained), "missing_records": str(missing), "invalid_records_or_metadata": "0",
              "dropped": str(max(0, head - CAPACITY))}
    for key, value in wanted.items():
        require(fields[key] == value, f"{key}={fields[key]}, expected {value}")


def check_interruption(data, seed, mode):
    published = mode == "head"
    head = 513 if published else 512
    require(struct.unpack_from("<2Q", data, 128) == (head, 0), f"{mode}: head or cycle changed")
    rows = single_ring(data, complete=False)  # validates header, seal, each sequence, tick and checksum
    require([r[0] for r in rows] == list(range(2, head + 1)), f"{mode}: wrong visible prefix")
    require(data[256:] == seed[128:], f"{mode}: another slot was modified")
    row = data[192:256]
    seq, tick, actor, kind, value, context, detail, crc = struct.unpack("<8Q", row)
    require(seq == 513, f"{mode}: overwrite did not invalidate the old sequence")
    if mode == "invalidate":
        require(row[8:] == seed[72:128], "payload changed before invalidation barrier")
    elif mode == "payload":
        require(tick > 0 and (actor, kind, value, context) == (0, 12, 96, 0), "missing partial payload")
        require(row[48:] == seed[112:128], "detail or checksum changed before its store")
    else:
        require(tick > 0 and (actor, kind, value, context, detail) == (0, 12, 96, 0, 102), "incorrect completed row")
        require(crc == checksum(row[:56]), f"{mode}: incorrect new row checksum")
    return head, len(rows), int(not published)


def workers(mio, work):
    # Compile the normal public pipeline against this checkout, even when a
    # bootstrap CLI is used to run this test. No worker runtime seam is needed.
    builder, image = work / "worker-builder", work / "worker"
    run([mio, "build", HERE.parent / "build/witness.mio", "--bunko-root", ROOT / "bunko", "-o", builder], ROOT)
    run([builder, ROOT, HERE / "worker.mio", ROOT / "bunko", image, "capture.mttd", "normal", "en-US"], work)
    run(["codesign", "--verify", "--strict", image], work)
    for mode in ("joined", "live"):
        for exhausted in (False, True):
            directory = work / f"{mode}-{exhausted}"
            directory.mkdir()
            path = directory / "capture.mttd"
            base = 128 + RING
            with subprocess.Popen([image, mode], cwd=directory, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE, start_new_session=True, preexec_fn=limits) as child:
                try:
                    require(select.select([child.stdout], [], [], 5)[0] and os.read(child.stdout.fileno(), 1) == b"2",
                            "first worker did not join")
                    # Slot 1 is idle: the first join returned and the main
                    # thread cannot start a successor until we release stdin.
                    data = path.read_bytes()
                    head, = struct.unpack_from("<Q", data, base)
                    before = ring_rows(data, base, head, 512, 1, False)
                    require([(r[1], r[2]) for r in before if r[2] in (17, 18)] == [(1, 17), (1, 18)],
                            "expected the first real worker lifetime")
                    if exhausted:
                        seed = seed_ring(MAX_SEQ - 1, worker=True)
                        with path.open("r+b", buffering=0) as f:
                            require(os.pwrite(f.fileno(), seed, base) == len(seed), "incomplete idle-slot seed")
                    stdout, stderr = child.communicate(b"x", timeout=10)
                finally:
                    if child.poll() is None:
                        os.killpg(child.pid, signal.SIGKILL)
                        child.wait(timeout=5)
            expected = b"pending" if mode == "live" else b"37"
            require(b"2" + stdout == b"21\n257\n" + expected + b"\n", "worker result or generation changed")
            require(child.returncode == (74 if exhausted else 0), "worker overflow was hidden at process exit")
            diagnostic = b"E_TRACE_SEQUENCE_LIMIT recording reached the V1 sequence limit\n" if exhausted else b""
            require(stderr == diagnostic, "unexpected worker diagnostic")
            data = path.read_bytes()
            seal, = struct.unpack_from("<Q", data, 120)
            complete = not exhausted and mode == "joined"
            require(seal == (int.from_bytes(b"DONE", "little") if complete else 0), "incorrect worker seal")
            head, cycle = struct.unpack_from("<2Q", data, base)
            rows = ring_rows(data, base, head, 512, 1, complete)
            if exhausted:
                require((head, cycle, len(rows)) == (MAX_SEQ, MAX_SEQ - 1025, 512), "worker overflow damaged its window")
                require(rows[-1][1:3] == (257, 17), "last worker event was not the real second CREATE")
                for seq, *_ in rows[:-1]:
                    at = offset(1, seq)
                    require(data[at:at + 64] == seed[at - base:at - base + 64], "worker overflow changed prehistory")
            else:
                require(any(r[1:3] == (257, 18) for r in rows) == complete, "wrong second worker lifetime")
            listing = run([mio, "trace", "inspect", path], work, status=0 if complete else 1, timeout=10)
            require(b"invalid_records_or_metadata=0\n" in listing and b"missing_records=0\n" in listing,
                    "reader rejected worker recording")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mio", type=Path, required=True)
    mio = parser.parse_args().mio.resolve()
    if (platform.system(), platform.machine()) != ("Darwin", "arm64"):
        parser.error("Darwin ARM64 native host required")
    with tempfile.TemporaryDirectory(prefix="mio-publication-") as tmp:
        work = Path(tmp)
        workers(mio, work)
        builder = build_private_driver(mio, HERE / "driver.mio", work)
        for mode in ("finish", "overflow", "invalidate", "payload", "checksum", "head"):
            directory = work / mode
            directory.mkdir()
            seed_path, image, path = (directory / n for n in ("seed", "probe", "capture.mttd"))
            boundary = mode in ("finish", "overflow")
            seed = seed_ring(MAX_SEQ - 1 if boundary else CAPACITY)
            seed_path.write_bytes(seed)
            run([builder, image, seed_path, mode], directory, timeout=30)
            run(["codesign", "--verify", "--strict", image], directory, timeout=10)
            if not boundary:
                kill_at_stop(image, directory)
                head, retained, missing = check_interruption(path.read_bytes(), seed, mode)
                inspect(mio, path, head, retained, missing, False)
                continue
            complete = mode == "finish"
            snapshot = run([image], directory, status=0 if complete else 74, preexec_fn=limits,
                           error=b"" if complete else b"E_TRACE_SEQUENCE_LIMIT bounded test\n", timeout=10)
            data = path.read_bytes()
            require(not snapshot if complete else data == snapshot, "overflow changed previously committed bytes")
            require(struct.unpack_from("<2Q", data, 128) == (MAX_SEQ, MAX_SEQ - 1 - 1024), "lost head or cycle")
            rows = single_ring(data, complete=complete)
            expected = (2, 0, 0, 0) if complete else (12, 96, 0, 102)
            require(len(rows) == 512 and rows[-1] == (MAX_SEQ, *expected), "wrong final representable row")
            for seq, *_ in rows[:-1]:
                at = offset(0, seq)
                require(data[at:at + 64] == seed[at - 128:at - 64], f"modified prehistory at {seq}")
            inspect(mio, path, MAX_SEQ, 512, 0, complete)
    print("native max sequence, joined/active workers and four SIGKILL publication boundaries verified")


if __name__ == "__main__":
    main()
