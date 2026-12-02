"""Exercise the real Darwin writer, its kernel results and its ownership handoff."""
import argparse
import errno
import os
import platform
import select
import shutil
import signal
import struct
import subprocess
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
SUITE = HERE.parent
sys.path.insert(0, str(SUITE))
from harness import ROOT, build_private_driver, run, single_ring, trace_streams
from publication.verify import limits, require

RECORDER = Path("kiso/aot/lower/flight_recorder.mio")
SYNC_ERROR = b"E_TRACE_SYNC could not synchronize the trace file\n"
UNSET = (1 << 64) - 1


def insert(source, anchor, code):
    require(source.count(anchor) == 1, f"expected one emitter boundary: {anchor}")
    return source.replace(anchor, anchor + "\n" + code)


def writer_probe(source):
    source = insert(source, '    arm64.assembler_cbnz_x(code, 11, "trace_writer_claim");',
                    '    writer_accepted(code, patches);')
    source = insert(source, '    wr_num(code, 2, 1); // MS_ASYNC',
                    '    moshi (arm64.assembler_label_word(code, "aligned") < 0 && arm64.assembler_label_word(code, "kill_flush") < 0) { emit(code, arm64.add_imm_x(0, 0, 1, iie)); }')
    source = insert(source, '    trace_syscall(code, 65); // msync', '    writer_returned(code, patches);')
    source = insert(source, '    arm64.assembler_label(code, "trace_writer_exit");', '    signal_gate(code, patches, 2);')
    source = insert(source, '    arm64.assembler_cbnz_x(code, 12, "trace_sync_error");',
                    '    close_waiting(code, patches);')
    return insert(source, '    arm64.assembler_label(code, "trace_write_error_message");', '    dump_state(code, patches);')


def capture(image, folder, kill):
    with subprocess.Popen([image], cwd=folder, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          preexec_fn=limits, start_new_session=True) as child:
        try:
            if kill:
                deadline = time.monotonic() + 6
                while time.monotonic() < deadline:
                    pid, status = os.waitpid(child.pid, os.WNOHANG | os.WUNTRACED)
                    if pid:
                        require(os.WIFSTOPPED(status) and os.WSTOPSIG(status) == signal.SIGSTOP,
                                "writer did not stop at its flush")
                        os.killpg(child.pid, signal.SIGKILL)
                        break
                    time.sleep(0.01)
                else:
                    raise TimeoutError("writer did not reach the kernel return")
            out, err = child.communicate(timeout=6)
            return child.returncode, out, err
        finally:
            if child.poll() is None:
                child.kill()


def single_tests(mio, work, bunko):
    src = bunko / RECORDER
    src.write_text(writer_probe(src.read_text()))
    builder = build_private_driver(mio, HERE / "driver.mio", work, bunko)
    cases = {"early": (0, errno.EINVAL, 1, 2, 74), "race": (3, errno.EINVAL, 1, 2, 74),
             "aligned": (3, 0, 0, 1, 0), "held": (3, UNSET, 0, 3, 74),
             "kill_flush": (3, 0, 0, 3, -signal.SIGKILL)}
    for mode, (main_state, result, carry, final_state, exit_code) in cases.items():
        folder = work / mode
        folder.mkdir()
        image = folder / "witness"
        run([builder, image, mode], folder)
        run(["codesign", "--verify", "--strict", image], folder)
        started = time.monotonic()
        status, audit, error = capture(image, folder, mode == "kill_flush")
        elapsed = time.monotonic() - started
        (folder / "audit.bin").write_bytes(audit)
        (folder / "stderr").write_bytes(error)
        require((status, error) == (exit_code, SYNC_ERROR if exit_code == 74 else b""), f"{mode}: exit {status}, {error!r}")
        own, busy, actual, nzcv, final = struct.unpack("<5Q", audit)
        require((own, busy, actual, (nzcv >> 29) & 1, final) == (3, main_state, result, carry, final_state),
                f"{mode}: unexpected writer or main state {own,busy,actual,nzcv,final}")
        require(mode != "held" or elapsed >= 1.9, f"timeout expired early after {elapsed}s including periodic poll")
        path = folder / "capture.mttd"
        rows = single_ring(path.read_bytes(), complete=status == 0)
        require([r[1] for r in rows] == [1, 2], f"{mode}: unexpected retained prefix")
        inspection = run([mio, "--lang=en-US", "trace", "inspect", path], folder, status=0 if status == 0 else 1)
        require((b"status=complete\n" if status == 0 else b"status=incomplete\n") in inspection, f"{mode}: reader status")
        print(mode, "states", own, busy, final, "syscall", actual, (nzcv >> 29) & 1, "exit", status, "seconds", round(elapsed, 3), flush=True)


def exact(stream, n):
    answer = b""
    deadline = time.monotonic() + 8
    while len(answer) < n:
        ready, _, _ = select.select([stream], [], [], max(0, deadline - time.monotonic()))
        require(bool(ready), "timeout waiting for the worker or writer checkpoint")
        part = os.read(stream.fileno(), n - len(answer))
        require(bool(part), "unexpected EOF at checkpoint")
        answer += part
    return answer


def active_test(mio, work, bunko, clean):
    work.mkdir()
    src = bunko / RECORDER
    text = clean
    text = insert(text, '    wr_num(code, 2, 1); // MS_ASYNC',
                  '    emit(code, arm64.add_imm_x(0, 0, 1, iie));')
    # The helper writes its actual state to a pipe after releasing its failed flush.
    text = insert(text, '    emit(code, arm64.stlr_x(10, 20));',
                  '    move_x(code, 1, 20); wr_num(code, 0, 2); wr_num(code, 2, 8); trace_syscall(code, 4);')
    src.write_text(text)
    builder = build_private_driver(mio, SUITE / "gc/driver.mio", work, bunko)
    image = work / "worker"
    run([builder, ROOT, HERE / "active.mio", bunko, image, "workers"], work)
    run(["codesign", "--verify", "--strict", image], work)
    with subprocess.Popen([image], cwd=work, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          preexec_fn=limits) as child:
        try:
            require(exact(child.stdout, 2) == b"1\n", "managed worker did not start")
            require(struct.unpack("<Q", exact(child.stderr, 8)) == (2,), "writer did not publish its failure")
            out, err = child.communicate(b"x", timeout=6)
            require((child.returncode, out, err) == (74, b"", b"fixture I/O error\n"), "active producer masked the failed writer")
        finally:
            if child.poll() is None:
                child.kill()
    rows = trace_streams((work / "fixture.mttd").read_bytes(), 129, complete=False)
    require(rows[0][-1][2] == 2 and [row[2] for row in rows[1] if row[2] in (17, 18)] == [17], "expected a live producer at exit")
    print("active writer failed while the managed producer remained live; exit 74 and unsealed", flush=True)


def suite(mio, work, source):
    bunko = work / "bunko"
    shutil.copytree(ROOT / "bunko", bunko)
    clean = source.read_text()
    (bunko / RECORDER).write_text(clean)
    single_tests(mio, work, bunko)
    active_test(mio, work / "live", bunko, clean)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mio", type=Path, required=True)
    args = parser.parse_args()
    if (platform.system(), platform.machine()) != ("Darwin", "arm64"):
        parser.error("Darwin ARM64 host required")
    with tempfile.TemporaryDirectory(prefix="mio-trace-writer-") as tmp:
        suite(args.mio.resolve(), Path(tmp), ROOT / "bunko" / RECORDER)
