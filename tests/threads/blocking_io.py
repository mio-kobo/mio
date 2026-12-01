"""Keep stdin idle and stderr undrained until Mio prints the collecting thread's checksum."""
import os
from pathlib import Path
import selectors
import signal
import subprocess
import tempfile
import time


def waited_in_open(process):
    deadline = time.monotonic() + 30
    tasks = Path(f"/proc/{process.pid}/task")
    while process.poll() is None and time.monotonic() < deadline:
        for task in tasks.iterdir():
            if task.name == str(process.pid):
                continue
            try:
                # Linux AMD64's raw open syscall is 2. The worker sends
                # readiness before opening its FIFO and has no other open.
                if (task / "syscall").read_bytes().startswith(b"2 "):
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
                if not waited_in_open(process):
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


def check(image):
    problems = check_fifo_open(image)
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
