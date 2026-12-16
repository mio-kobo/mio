#!/usr/bin/env python3
"""Native CLI integration checks for package parallelism and ordered reports."""

import argparse
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile


def without_durations(value):
    if isinstance(value, dict):
        return {key: without_durations(item) for key, item in value.items() if key != "duration_ms"}
    if isinstance(value, list):
        return [without_durations(item) for item in value]
    return value


def test_parallel(cli, bunko, work, require_overlap):
    target = "test packages"
    temp = work / "tmp"
    temp.mkdir()
    for name, source in {
        "a": 'waza test_first() -> unit { chant("from A"); }\n'
             'waza test_skipped() -> unit { testing.skip("fixture skip"); }\n',
        "b": 'waza test_failure() -> unit { testing.fail("fixture failure"); }\n'
             'waza test_resource_limit() -> unit { os.exit(142); }\n',
        "c": 'waza test_last() -> unit { chant("from C"); }\n',
        "d": 'waza test_invalid_signature(value: int64) -> unit {}\n',
    }.items():
        package = work / target / name
        package.mkdir(parents=True)
        (package / "cases_test.mio").write_text(
            'yobu "kiso/testing";\nyobu "kiso/os";\n' + source, encoding="utf-8"
        )
    env = dict(os.environ, MIO_BUNKO=str(bunko), TEMP=str(temp), TMP=str(temp))

    def run(package, *options):
        args = [cli, "test", package, "--lang=en-US", "--color=never", *options]
        with subprocess.Popen(args, cwd=work, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as proc:
            try:
                out, err = proc.communicate(timeout=180)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.communicate()
                raise
            temp_root = temp if os.name == "nt" else Path("/tmp")
            assert not (temp_root / f"mio-test-{proc.pid}").exists(), args
            return proc.returncode, out.decode("utf-8"), err.decode("utf-8")

    first = f"{target}/a"
    for options in [("-j", "1"), ("-j=4",), ("--jobs", "2"), ("--jobs=8",)]:
        code, out, err = run(first, *options, "--format=json")
        assert code == 0 and json.loads(out)["summary"]["passed"] == 1, (options, out, err)
    for options in [("-j",), ("-j=0",), ("-j", "-1"), ("--jobs", "abc"),
                    ("--jobs=",), ("--jobs=1.5",), ("--jobs=9223372036854775808",)]:
        code, out, err = run(first, "--format=json", *options)
        assert code == 2 and not out and "E_OPTIONS" in err and "positive integer" in err, (options, out, err)

    recursive = f"{target}/..."
    serial = run(recursive, "-j", "1", "--verbose")
    parallel = run(recursive, "-j", "4", "--verbose")
    def strip_times(text):
        return re.sub(r"\d+\.\d{3}s", "<time>", text)

    assert serial[0] == parallel[0] == 1, (serial, parallel)
    assert tuple(map(strip_times, serial[1:])) == tuple(map(strip_times, parallel[1:])), (serial, parallel)
    assert "Tests complete: 2 passed, 3 failed" in parallel[1], parallel
    assert "Tests skipped: 1" in parallel[1], parallel
    human_cases = re.findall(r"^--- \w+: (test_\w+)", parallel[1], flags=re.MULTILINE)
    assert human_cases == ["test_first", "test_skipped", "test_failure", "test_resource_limit", "test_last"], parallel

    serial = run(recursive, "--jobs=1", "--format=json")
    parallel = run(recursive, "--jobs=4", "--format=json")
    assert serial[0] == parallel[0] == 1, (serial, parallel)
    expected = without_durations(json.loads(serial[1]))
    actual = without_durations(json.loads(parallel[1]))
    assert actual == expected, (expected, actual)
    assert actual["summary"] == {"status": "failed", "passed": 2, "failed": 3}, actual
    assert [package["path"] for package in actual["packages"]] == [f"{target}/{name}" for name in "abcd"], actual
    assert actual["packages"][3]["tests"][0]["status"] == "compile_failed", actual
    errors = [case.get("error", {}).get("code") for case in actual["packages"][1]["tests"]]
    assert "E0604" in errors, actual

    if require_overlap:
        # Each of two packages must publish its marker and observe the other
        # while running. A silently serialized implementation fails this check.
        for own, peer in [("left", "right"), ("right", "left")]:
            package = work / "overlap" / own
            package.mkdir(parents=True)
            (package / "cases_test.mio").write_text(
                'yobu "kiso/fs";\nyobu "kiso/os";\nyobu "kiso/testing";\n'
                'waza test_overlap() -> unit {\n'
                f'    testing.expect(fs.write_all("{own}.ready", []).error == mu, "write marker");\n'
                '    kaku until = os.monotonic_ms() + 4000;\n'
                f'    aida (!fs.exists("{peer}.ready") && os.monotonic_ms() < until) {{}}\n'
                f'    testing.expect(fs.exists("{peer}.ready"), "peer package ran concurrently");\n'
                '}\n', encoding="utf-8"
            )
        code, out, err = run("overlap/...", "-j", "4", "--format=json")
        assert code == 0 and json.loads(out)["summary"]["passed"] == 2, (code, out, err)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mio", type=Path, required=True)
    parser.add_argument("--bunko-root", type=Path, required=True)
    parser.add_argument("--require-overlap", action="store_true")
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="mio-test-parallel-") as name:
        test_parallel(args.mio.resolve(), args.bunko_root.resolve(), Path(name), args.require_overlap)
