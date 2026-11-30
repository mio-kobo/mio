#!/usr/bin/env python3
"""Check Chinese help from a native x64 Mio CLI in the Windows API emulator."""
import argparse
from pathlib import Path

from emu import Emu


def help_output(image, topic, codepage=None):
    command = "mio.exe --lang zh-CN --color=never help" + topic
    result = Emu(image, command_line=command, console_codepage=codepage).run()
    status, output, errors, violations = result
    if status != 0 or errors or violations:
        raise AssertionError(f"{command} ({codepage}): {result!r}")
    return output


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("exe", type=Path, help="native Windows AMD64 Mio CLI")
    image = parser.parse_args().exe.read_bytes()
    for topic, expected in (("", "用法"), (" build", "从 Mio 源码构建原生可执行文件")):
        redirected = help_output(image, topic)
        if expected not in redirected.decode("utf-8"):
            raise AssertionError(f"missing translation in redirected help{topic}: {expected}")
        for codepage in ("cp437", "cp936"):
            if help_output(image, topic, codepage) != redirected:
                raise AssertionError(f"{codepage} console output differs from redirected help{topic}")
    print("Chinese global and build help match UTF-8 redirection under CP437 and CP936")


if __name__ == "__main__":
    main()
