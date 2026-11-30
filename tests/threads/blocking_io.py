"""Keep stdin idle and stderr undrained until Mio prints the collecting thread's checksum."""
import os
from pathlib import Path
import selectors
import signal
import subprocess


def check(image):
    problems = []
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
