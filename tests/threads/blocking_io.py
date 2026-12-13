"""Keep stdin idle and stderr undrained until Mio prints the collecting thread's checksum."""
import os
from pathlib import Path
import selectors
import shutil
import signal
import subprocess
import tempfile
import time


def waited_in_syscall(process, number):
    deadline = time.monotonic() + 30
    tasks = Path(f"/proc/{process.pid}/task")
    prefix = f"{number} ".encode()
    while process.poll() is None and time.monotonic() < deadline:
        for task in tasks.iterdir():
            if task.name == str(process.pid):
                continue
            try:
                if (task / "syscall").read_bytes().startswith(prefix):
                    return True
            except FileNotFoundError:
                continue
        time.sleep(0.01)
    return False


def check_fifo_open(image):
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "input"
        os.mkfifo(path)
        with subprocess.Popen([str(Path(image).resolve()), "open", str(path)], stdin=subprocess.PIPE,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True) as process:
            try:
                # The worker sends readiness before its only open call.
                if not waited_in_syscall(process, 2):
                    return ["open: worker did not reach the FIFO open within 30 seconds"]
                process.stdin.write(b"\n")
                process.stdin.flush()
                with selectors.DefaultSelector() as selector:
                    selector.register(process.stdout, selectors.EVENT_READ)
                    if not selector.select(30):
                        return ["open: collector made no progress while the worker opened a FIFO"]
                    checksum = process.stdout.readline()
                if checksum != b"20000\n":
                    return [f"open: unexpected allocator checksum {checksum!r}"]
                fd = os.open(path, os.O_WRONLY | os.O_NONBLOCK)
                with os.fdopen(fd, "wb") as peer:
                    peer.write(b"Q")
                output, errors = process.communicate(timeout=30)
                if (process.returncode, output, errors) != (0, b"81\n", b""):
                    return [f"open: exit {process.returncode}, stdout {output!r}, stderr {errors!r}"]
            except (OSError, subprocess.TimeoutExpired) as error:
                return [f"open: {error}"]
            finally:
                if process.poll() is None:
                    os.killpg(process.pid, signal.SIGKILL)
                    process.wait()
    return []


def check_directory_read(image):
    strace = shutil.which("strace")
    if strace is None:
        print("blocking_io directory: SKIP (strace not installed)")
        return []
    with tempfile.TemporaryDirectory() as directory:
        trace = Path(directory) / "getdents.trace"
        # Keep Popen's PID as the Mio process so /proc can identify the worker.
        command = [strace, "-Dfqq", "-o", str(trace), "-e", "trace=getdents64,write",
                   "-e", "inject=getdents64:delay_enter=10s:when=1", str(Path(image).resolve()), "directory"]
        with subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              start_new_session=True) as process:
            try:
                if not waited_in_syscall(process, 217):
                    return ["directory: worker did not reach getdents64 within 30 seconds"]
                output, errors = process.communicate(b"\n", timeout=30)
                if (process.returncode, output, errors) != (0, b"20000\n1\n", b""):
                    return [f"directory: exit {process.returncode}, stdout {output!r}, stderr {errors!r}"]
                # A successful allocation alone is insufficient: prove it
                # completed before the delayed getdents64 call returned.
                calls = trace.read_text()
                checksum = calls.find('write(1, "20000\\n"')
                refill = calls.find("(DELAYED)")
                if checksum < 0 or refill < 0 or checksum >= refill:
                    return ["directory: allocator checksum did not precede the delayed getdents64 result"]
            except (OSError, subprocess.TimeoutExpired) as error:
                return [f"directory: {error}"]
            finally:
                if process.poll() is None:
                    os.killpg(process.pid, signal.SIGKILL)
                    process.wait()
    return []


def check(image):
    problems = check_fifo_open(image)
    problems.extend(check_directory_read(image))
    for mode, expected in (("read", 81), ("write", 1048576), ("poll", 1), ("spawn", 0)):
        with subprocess.Popen([str(Path(image).resolve()), mode], stdin=subprocess.PIPE,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True) as process:
            try:
                with selectors.DefaultSelector() as selector:
                    selector.register(process.stdout, selectors.EVENT_READ)
                    if not selector.select(30):
                        problems.append(f"{mode}: collector made no progress within 30 seconds")
                        continue
                    checksum = process.stdout.readline()
                output, data = process.communicate(b"Q\n", timeout=30)
                expected_data = b"M" * expected if mode == "write" else b""
                if (process.returncode, checksum, output, data) != (0, b"20000\n", f"{expected}\n".encode(), expected_data):
                    problems.append(f"{mode}: exit {process.returncode}, output {checksum + output!r}, "
                                    f"stderr length {len(data)}, prefix {data[:80]!r}")
            except subprocess.TimeoutExpired:
                problems.append(f"{mode}: worker did not complete after the pipe was released")
            finally:
                if process.poll() is None:
                    os.killpg(process.pid, signal.SIGKILL)
                    process.wait()
    return problems
