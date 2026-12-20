#!/usr/bin/env python3
"""Negative contract tests; no Go or target-native runtime required."""
import argparse
import importlib.util
import json
import os
import re
import io
import shutil
import tarfile
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import shlex
import unittest
from unittest.mock import patch

sys.dont_write_bytecode = True
HERE = Path(__file__).resolve().parent


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


runner = load("ci_runner", HERE / "runner.py")
verify = load("ci_verify", HERE / "verify.py")
isolation = load("release_isolation", HERE / "release_isolation.py")
plan = load("ci_plan", HERE / "plan.py")
native = load("ci_native_platforms", HERE / "native_platforms.py")
bunko_matrix = load("ci_bunko_matrix", HERE / "bunko_matrix.py")
thread_bench = load("ci_thread_bench", HERE / "thread_bench.py")
bunko_matrix = load("ci_bunko_matrix", HERE / "bunko_matrix.py")


class ContractTests(unittest.TestCase):
    def test_native_cli_version_matches_checkout_or_distribution(self):
        cases = (
            (None, "2.2.0-dev", "PASS"),
            (None, "2.1.2-dev", "FAIL"),
            ("2.2.0-pr.0123456789ab", "2.2.0-pr.0123456789ab", "PASS"),
            ("2.2.0-pr.0123456789ab", "2.2.0-pr.0123456789ac", "FAIL"),
            ("2.2.0", "2.2.0", "PASS"),
            ("2.2.0", "2.2.0-dev", "FAIL"),
        )
        for distribution, actual, expected in cases:
            with self.subTest(distribution=distribution, actual=actual), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                (root / "VERSION").write_text("2.2.0\n", encoding="utf-8")
                if distribution is not None:
                    (root / "distribution-input.json").write_text(json.dumps({"version": distribution}), encoding="utf-8")
                with patch.object(native, "ROOT", root):
                    report = native.Report("linux-amd64", root / "report")
                    banner = f"mio v{actual} (pure Mio Native AOT)\n"
                    with patch.object(native, "run", return_value=(0, banner, "", 0)), patch.object(report, "check") as check:
                        native.cli_checks(report, Path("mio"), report.target, root)
                status = next(call.args[1] for call in check.call_args_list if call.args[0] == "cli-i18n-version")
                self.assertEqual(status, expected)

    def test_checked_channel_coverage_uses_both_native_thread_suites(self):
        row = next(row for row in bunko_matrix.build_inventory()
                   if (row["module"], row["function"]) == ("kiso/thread", "channel_new_checked"))
        for target, protocol in (("darwin-arm64", "darwin-thread-programs"), ("linux-amd64", "linux-thread-gc")):
            with self.subTest(target=target), tempfile.TemporaryDirectory() as directory:
                report = Path(directory) / "report.json"
                for status, expected in (("PASS", "PASS"), ("NOT_RUN", "UNVERIFIED")):
                    checks = [dict(name=protocol, status=status, engine="native")]
                    report.write_text(json.dumps(dict(target=target, checks=checks)))
                    loaded = bunko_matrix.load_reports(directory)
                    self.assertEqual(bunko_matrix.verdict(row, target, loaded[target])[0], expected)
        self.assertEqual(bunko_matrix.verdict(row, "windows-amd64", None)[0], "UNSUPPORTED")

    def test_dynamic_ffi_protocol_preserves_native_report_status(self):
        row = dict(tests=["protocol windows-dynamic-ffi"], unsupported={}, not_testable="")
        for status, expected in (("PASS", "PASS"), ("FAIL", "FAIL"), ("NOT_RUN", "UNVERIFIED"), (None, "UNVERIFIED")):
            with self.subTest(status=status), tempfile.TemporaryDirectory() as directory:
                checks = [] if status is None else [dict(name="windows-dynamic-ffi", status=status, engine="native")]
                (Path(directory) / "report.json").write_text(json.dumps(dict(target="windows-amd64", checks=checks)))
                loaded = bunko_matrix.load_reports(directory)
                actual, _ = bunko_matrix.verdict(row, "windows-amd64", loaded["windows-amd64"])
                self.assertEqual(actual, expected)

    def test_discovery_rejects_malformed_contract(self):
        for extra in (dict(module="../escape"), dict(engine="unknown"), dict(required_checks="native"),
                      dict(suite_checks={"quick": "native"}), dict(targets=["typo"]),
                      dict(covered_by="example"), dict(covered_by="missing")):
            with self.subTest(extra=extra), tempfile.TemporaryDirectory() as directory:
                module = Path(directory) / "internal/example"
                module.mkdir(parents=True)
                data = dict(module="example", targets=["linux-amd64"], suites=["quick"])
                data.update(extra)
                (module / "ci-module.json").write_text(json.dumps(data))
                (module / "test.sh").write_text("exit 1\n")
                with patch.object(runner, "ROOT", Path(directory)), self.assertRaises(ValueError):
                    runner.discover()

    def dispatch(self, modules, selected="all", execute=None, **environment):
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, MIO_CI_RESULTS=directory, **environment), \
             patch.object(runner, "discover", return_value=modules), \
             patch.object(runner.platform, "system", return_value="Linux"), \
             patch.object(runner.platform, "machine", return_value="x86_64"), \
             patch.object(runner.shutil, "which", return_value="tool"):
            if execute is None:
                code = runner.run(["linux-amd64", selected, "quick"])
            else:
                with patch.object(runner, "execute", side_effect=execute):
                    code = runner.run(["linux-amd64", selected, "quick"])
            report = json.loads(next(Path(directory).glob("*/report.json")).read_text())
            return code, report

    def test_parallel_dispatch_matches_serial_report_and_drains_before_serial_module(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            task = root / "task.py"
            task.write_text(
                "import os, pathlib, sys, tempfile, time\n"
                "pathlib.Path(tempfile.gettempdir(), 'fixed-output').open('x').close()\n"
                "with open(os.environ['EVENTS'], 'a') as stream: print('start', sys.argv[1], file=stream)\n"
                "time.sleep(0.4)\n"
                "pathlib.Path(tempfile.gettempdir(), 'fixed-output').unlink()\n"
                "with open(os.environ['EVENTS'], 'a') as stream: print('end', sys.argv[1], file=stream)\n",
                encoding="utf-8",
            )
            modules = {}
            for name in ("one", "two", "three", "exclusive", "after"):
                script = root / f"{name}.sh"
                script.write_text(
                    f'exec "$PYTHON" "{HERE / "runner.py"}" check command witness "$PYTHON" "{task}" {name}\n',
                    encoding="utf-8",
                )
                modules[name] = dict(module=name, script=str(script), engine="infrastructure",
                                     targets=["linux-amd64"], suites=["quick"], required_checks=["witness"],
                                     serial=name == "exclusive")
            reports = []
            for jobs in (1, 3):
                events = root / f"events-{jobs}"
                code, report = self.dispatch(modules, MIO_CI_JOBS=str(jobs), TMPDIR=str(root), EVENTS=str(events))
                self.assertEqual(code, 0, report)
                reports.append((report["status"], report["selected_modules"], report["summary"], [
                    (row["module"], row["status"], [(check["name"], check["status"]) for check in row["checks"]])
                    for row in report["checks"]
                ]))
                active = set()
                peak = 0
                for event in events.read_text().splitlines():
                    operation, name = event.split()
                    if operation == "start":
                        if name == "exclusive":
                            self.assertFalse(active)
                        self.assertNotIn("exclusive", active)
                        active.add(name)
                        peak = max(peak, len(active))
                    else:
                        active.remove(name)
                self.assertFalse(active)
                self.assertLessEqual(peak, jobs)
                self.assertGreaterEqual(peak, 1 if jobs == 1 else 2)
            self.assertEqual(*reports)

    def test_all_skipped_is_not_success(self):
        modules = {"fake": dict(module="fake", engine="infrastructure", targets=["macos-arm64"], suites=["quick"])}
        code, report = self.dispatch(modules)
        self.assertEqual((code, report["status"], report["checks"][0]["status"]), (2, "NOT_RUN", "SKIP"))
        code, report = self.dispatch({})
        self.assertEqual((code, report["status"]), (2, "NOT_RUN"))

    def test_invalid_module(self):
        code, report = self.dispatch({}, selected="missing")
        self.assertEqual((code, report["status"]), (2, "NOT_RUN"))
        self.assertIn("unknown module", report["reason"])

    def test_invalid_timeout(self):
        for value in ("nan", "inf", "0", "-1", "wrong"):
            with self.subTest(value=value):
                code, report = self.dispatch({}, MIO_CI_MODULE_TIMEOUT=value)
                self.assertEqual((code, report["status"]), (2, "NOT_RUN"))

    def test_interrupted_module_cannot_publish_success(self):
        modules = {"fake": dict(module="fake", engine="infrastructure", targets=["linux-amd64"], suites=["quick"], script="fake.sh")}
        def execute(argv, timeout, env):
            raise KeyboardInterrupt()
        code, report = self.dispatch(modules, execute=execute)
        self.assertEqual((code, report["status"]), (2, "NOT_RUN"))
        self.assertIn("interrupted", report["reason"])

    def test_malformed_module_report_does_not_hide_later_failure(self):
        modules = {name: dict(module=name, engine="infrastructure", targets=["linux-amd64"], suites=["quick"], script="fake.sh") for name in ("broken", "failure")}
        def execute(argv, timeout, env):
            Path(env["MIO_CI_CHECKS"]).write_text('{"name":"bad","status":"UNKNOWN"}\n' if "broken" in env["MIO_CI_MODULE_DIR"] else '{"name":"failed","status":"FAIL"}\n')
            return 0, b"", b"", "PASS", "", 1
        code, report = self.dispatch(modules, execute=execute)
        self.assertEqual((code, report["status"]), (2, "FAIL"))
        self.assertEqual([m["status"] for m in report["checks"]], ["NOT_RUN", "FAIL"])

    def test_native_current_source_build_is_reused(self):
        modules = {name: dict(module=name, targets=["linux-amd64"], suites=["quick"], script="fake.sh") for name in ("one", "two")}
        builds = []
        signatures = []
        image = bytes.fromhex("cffaedfe0c0000010000000002000000") + bytes(16)
        def execute(argv, timeout, env):
            if "/usr/bin/sandbox-exec" in argv:
                self.assertIn("PATH=", argv)
                self.assertIn("SOURCE=" + str(runner.ROOT), argv)
                self.assertNotIn(runner.ROOT, Path(argv[-1]).parents)
                builds.append(argv)
                Path(argv[-1]).write_bytes(image)
            elif argv[0] == "/usr/bin/codesign":
                signatures.append(Path(argv[-1]).name)
            else:
                self.assertEqual(Path(env["MIO_CI_MIO"]).read_bytes(), image)
                Path(env["MIO_CI_CHECKS"]).write_text('{"name":"native","kind":"mio","layer":"native","status":"PASS"}\n')
            return 0, b"", b"", "PASS", "", 1
        with tempfile.TemporaryDirectory() as directory:
            seed = Path(directory) / "seed"
            seed.write_bytes(b"seed")
            with patch.object(runner, "SEED_SHA256", runner.hashlib.sha256(b"seed").hexdigest()):
                code, report = self.dispatch(modules, execute=execute, MIO_NATIVE_SEED=str(seed))
        self.assertEqual((code, report["status"], len(builds)), (0, "PASS", 2))
        self.assertEqual(signatures, ["bootstrap-stage", "mio-A"])
        self.assertIn("selfhost/bootstrap-stage", builds[0])
        self.assertEqual(builds[1][-2], builds[0][-1])
        self.assertEqual(report["builds"][0]["stage_sha256"], runner.hashlib.sha256(image).hexdigest())

    def test_failed_source_build_cannot_pass_or_rebuild_per_module(self):
        modules = {name: dict(module=name, targets=["linux-amd64"], suites=["quick"], script="fake.sh", required_checks=["native", "independent"]) for name in ("one", "two")}
        calls = []
        def execute(argv, timeout, env):
            calls.append(argv)
            return 1, b"", b"old_sweep_enabled undefined", "FAIL", "compile failed", 1
        with tempfile.TemporaryDirectory() as directory:
            seed = Path(directory) / "seed"
            seed.write_bytes(b"seed")
            with patch.object(runner, "SEED_SHA256", runner.hashlib.sha256(b"seed").hexdigest()):
                code, report = self.dispatch(modules, execute=execute, MIO_NATIVE_SEED=str(seed))
        self.assertEqual((code, report["status"], len(calls)), (1, "FAIL", 1))
        self.assertTrue(all(m["status"] == "NOT_RUN" for m in report["checks"]))
        self.assertTrue(all(c["status"] == "NOT_RUN" for m in report["checks"] for c in m["checks"]))

    def test_mio_skips_and_nonzero_failure_details(self):
        data = dict(packages=[dict(tests=[dict(name="skipped", status="skipped")])], summary=dict(passed=0, failed=0))
        self.assertEqual(runner.assess("mio", 0, json.dumps(data).encode(), "PASS", "")[0], "NOT_RUN")
        data["packages"][0]["tests"][0]["status"] = "failed"
        data["summary"]["failed"] = 1
        status, _, tests = runner.assess("mio", 1, json.dumps(data).encode(), "FAIL", "exit 1")
        self.assertEqual((status, tests[0]["status"]), ("FAIL", "FAIL"))

    def test_timeout_kills_descendants(self):
        with tempfile.TemporaryDirectory() as directory:
            marker = Path(directory) / "orphan"
            child = "import time; from pathlib import Path; time.sleep(2); Path(" + repr(str(marker)) + ").touch()"
            parent = "import subprocess,sys,time; subprocess.Popen([sys.executable,'-c'," + repr(child) + "]); time.sleep(20)"
            result = self.command(parent, 0.4)
            self.assertEqual((result[3], result[4]), ("FAIL", "timeout"))
            time.sleep(2.2)
            self.assertFalse(marker.exists(), "timed out descendant survived")

    @unittest.skipUnless(shutil.which("bash") and shutil.which("git"), "Bash/Git unavailable")
    def test_parallel_children_and_redirection(self):
        with tempfile.TemporaryDirectory() as directory:
            script = Path(directory) / "test.sh"
            script.write_text('''set -euo pipefail
"$PYTHON" "$TEST_CI_RUNNER" check command child-fail "$PYTHON" -c 'raise SystemExit(9)' > "$MIO_CI_MODULE_DIR/redirect.log" 2>&1 &
failed=$!
"$PYTHON" "$TEST_CI_RUNNER" check command child-pass "$PYTHON" -c 'print(1)' &
passed=$!
result=0
wait "$failed" || result=$?
wait "$passed" || result=$?
exit "$result"
''', encoding="utf-8")
            modules = {"parallel": dict(module="parallel", engine="infrastructure", targets=["linux-amd64"], suites=["quick"], script=str(script))}
            code, report = self.dispatch(modules, TEST_CI_RUNNER=str(HERE / "runner.py"))
            self.assertEqual((code, report["status"]), (1, "FAIL"))
            self.assertEqual({r["status"] for r in report["checks"][0]["checks"]}, {"PASS", "FAIL"})

    def command(self, source, timeout=5):
        return runner.execute([sys.executable, "-c", source], timeout)

    def test_success(self):
        self.assertEqual(self.command("print('ok')")[3], "PASS")

    def test_false_assertion(self):
        self.assertEqual(self.command("assert 1 == 2")[3], "FAIL")

    def test_output_mismatch(self):
        result = subprocess.CompletedProcess([], 0, b"wrong\n", b"")
        with self.assertRaises(RuntimeError):
            verify.require_output(result, b"expected\n")

    def test_abnormal_exit(self):
        self.assertEqual(self.command("import os; os._exit(17)")[0], 17)

    def test_signal_death(self):
        result = self.command("import os,signal; os.kill(os.getpid(), signal.SIGTERM)")
        self.assertNotEqual(result[0], 0)
        self.assertEqual(result[3], "FAIL")

    @unittest.skipUnless(shutil.which("bash"), "Bash unavailable")
    def test_native_failure_still_runs_independent(self):
        source = shlex.quote((HERE / "common.sh").as_posix())
        result = runner.execute(["bash", "-c", "source " + source + "; ci_native() { return 1; }; ci_check() { echo independent-executed; }; ci_native_and_crosscheck native package independent echo oracle"], 5)
        self.assertEqual((result[0], result[3]), (1, "FAIL"))
        self.assertIn(b"independent-executed", result[1])

    def test_missing_tool(self):
        result = runner.execute(["mio-ci-nonexistent-tool-82ac"], 1)
        self.assertEqual((result[0], result[3]), (2, "NOT_RUN"))

    def test_timeout(self):
        result = self.command("import time; time.sleep(10)", 0.05)
        self.assertEqual((result[3], result[4]), ("FAIL", "timeout"))

    def test_empty_go_report(self):
        self.assertEqual(runner.assess("go", 0, b"", "PASS", "")[0], "NOT_RUN")

    def test_skipped_go_report(self):
        event = dict(Package="p", Test="TestSkipped", Action="skip")
        self.assertEqual(runner.assess("go", 0, json.dumps(event).encode(), "PASS", "")[0], "NOT_RUN")

    def test_empty_mio_report(self):
        data = dict(packages=[], summary=dict(passed=0, failed=0))
        self.assertEqual(runner.assess("mio", 0, json.dumps(data).encode(), "PASS", "")[0], "NOT_RUN")

    def test_failed_go_package_cannot_be_hidden(self):
        events = [dict(Package="p", Test="TestOK", Action="pass"), dict(Package="p", Action="fail")]
        self.assertEqual(runner.assess("go", 0, b"\n".join(json.dumps(e).encode() for e in events), "PASS", "")[0], "FAIL")

    def test_missing_native_seed_records_both_layers(self):
        host = runner.TARGETS["macos-arm64"]
        modules = {"fake": dict(module="fake", targets=["macos-arm64"], suites=["quick"], script="fake.sh", required_checks=["native", "independent"])}
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, MIO_CI_RESULTS=directory, MIO_NATIVE_SEED=""), \
             patch.object(runner, "discover", return_value=modules), \
             patch.object(runner.platform, "system", return_value=host[0]), \
             patch.object(runner.platform, "machine", return_value=host[1]), \
             patch.object(runner.shutil, "which", return_value="fake-tool"):
            self.assertEqual(runner.run(["macos-arm64", "fake", "quick"]), 2)
            report = json.loads(next(Path(directory).glob("*/report.json")).read_text())
            self.assertEqual([r["status"] for r in report["checks"][0]["checks"]], ["NOT_RUN", "NOT_RUN"])

    def test_lying_framework(self):
        # A framework's zero exit code cannot override independently wrong output.
        with self.assertRaises(RuntimeError):
            verify.require_output(subprocess.CompletedProcess([], 0, b"2\n", b""), b"1\n")

    def test_bad_arguments_and_platform(self):
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, MIO_CI_RESULTS=directory):
            self.assertEqual(runner.run([]), 2)
            self.assertEqual(runner.run(["windows-amd64", "core", "quick"]), 2)
            reports = list(Path(directory).glob("*/report.json"))
            self.assertEqual(len(reports), 2)
            self.assertTrue(all(json.loads(p.read_text())["status"] == "NOT_RUN" for p in reports))

    def test_aggregate_failure_and_empty_module(self):
        host = next(iter(runner.TARGETS.values()))
        for child_code, records, expected in ((1, [], 1), (0, [], 2),
                (0, [dict(name="failed-child", status="FAIL")], 1),
                (0, [dict(name="ok-child", status="PASS")], 0)):
            with self.subTest(child_code=child_code, records=records), tempfile.TemporaryDirectory() as directory:
                def fake_execute(argv, timeout, env=None):
                    if env and "MIO_CI_CHECKS" in env:
                        Path(env["MIO_CI_CHECKS"]).write_text("".join(json.dumps(r) + "\n" for r in records))
                        return child_code, b"", b"", "PASS" if child_code == 0 else "FAIL", "", 1
                    return 0, b"", b"", "PASS", "", 1
                modules = {"fake": dict(module="fake", engine="infrastructure", targets=["linux-amd64"], suites=["quick"], script="fake.sh")}
                with patch.dict(os.environ, MIO_CI_RESULTS=directory), patch.object(runner, "discover", return_value=modules), \
                     patch.object(runner.platform, "system", return_value=host[0]), \
                     patch.object(runner.platform, "machine", return_value=host[1]), \
                     patch.object(runner.shutil, "which", return_value="fake-tool"), \
                     patch.object(runner, "execute", side_effect=fake_execute):
                    self.assertEqual(runner.run(["linux-amd64", "fake", "quick"]), expected)

    def test_unsupported_module_suite_and_missing_dependency(self):
        host = runner.TARGETS["linux-amd64"]
        modules = {"fake": dict(module="fake", engine="infrastructure", targets=["linux-amd64"], suites=["quick"], script="fake.sh")}
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, MIO_CI_RESULTS=directory), \
             patch.object(runner, "discover", return_value=modules), \
             patch.object(runner.platform, "system", return_value=host[0]), \
             patch.object(runner.platform, "machine", return_value=host[1]):
            self.assertEqual(runner.run(["linux-amd64", "fake", "impossible"]), 2)
            with patch.object(runner.shutil, "which", return_value=None):
                self.assertEqual(runner.run(["linux-amd64", "fake", "quick"]), 2)

    def test_packaging_rejects_test_tools(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "polluted.tar.gz"
            with tarfile.open(path, "w:gz") as archive:
                for name in ("mio", "LICENSE", "README.txt", "runner.py"):
                    info = tarfile.TarInfo(name)
                    info.size = 4
                    archive.addfile(info, io.BytesIO(b"fake"))
            with self.assertRaisesRegex(RuntimeError, "unexpected or duplicate"):
                isolation.archive_audit(path)

    @unittest.skipUnless(shutil.which("bash") and shutil.which("git"), "Bash/Git unavailable")
    def test_real_dispatch_and_logging(self):
        host = runner.TARGETS["linux-amd64"]
        for source, expected in (("print('executed')", 0), ("assert False", 1), (None, 2)):
            with self.subTest(source=source), tempfile.TemporaryDirectory() as directory:
                script = Path(directory) / "test.sh"
                body = '#!/usr/bin/env bash\nset -euo pipefail\n'
                if source is not None:
                    body += '"$PYTHON" "$TEST_CI_RUNNER" check command independent "$PYTHON" -c ' + "'" + source.replace("'", '"') + "'\n"
                script.write_text(body, encoding="utf-8")
                modules = {"fake": dict(module="fake", engine="infrastructure", targets=["linux-amd64"], suites=["quick"], script=str(script))}
                with patch.dict(os.environ, MIO_CI_RESULTS=directory, TEST_CI_RUNNER=str(HERE / "runner.py")), \
                     patch.object(runner, "discover", return_value=modules), \
                     patch.object(runner.platform, "system", return_value=host[0]), \
                     patch.object(runner.platform, "machine", return_value=host[1]):
                    self.assertEqual(runner.run(["linux-amd64", "fake", "quick"]), expected)
                report_path = next(Path(directory).glob("*/report.json"))
                report = json.loads(report_path.read_text())
                self.assertEqual(report["status"], {0: "PASS", 1: "FAIL", 2: "NOT_RUN"}[expected])
                if source is not None:
                    record = report["checks"][0]["checks"][0]
                    self.assertEqual(record["exit_code"], expected)
                    self.assertTrue(all(Path(p).exists() for p in record["artifacts"]))

    @unittest.skipUnless(shutil.which("bash"), "Bash unavailable; POSIX pipeline NOT_RUN")
    def test_pipefail(self):
        result = runner.execute(["bash", "-c", "set -euo pipefail; (exit 7) | tee /dev/null"], 5)
        self.assertEqual(result[0], 7)


    def test_unregistered_bunko_tests_are_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            package = Path(directory) / "bunko/kiso/new"
            package.mkdir(parents=True)
            (package / "new_test.mio").write_text("waza test_new() -> unit {}")
            with patch.object(runner, "ROOT", Path(directory)), self.assertRaisesRegex(ValueError, "unregistered"):
                runner.discover()

    def test_wrong_seed_cannot_start_compiler_or_tests(self):
        modules = {"fake": dict(module="fake", targets=["linux-amd64"], suites=["quick"], script="fake.sh",
                                required_checks=["native"], suite_checks={"quick": ["independent"]})}
        with tempfile.TemporaryDirectory() as directory:
            seed = Path(directory) / "untrusted"
            seed.write_bytes(b"not the trusted Native V21 seed")
            def forbidden(*args):
                self.fail("untrusted seed or dependent tests executed")
            code, report = self.dispatch(modules, execute=forbidden, MIO_NATIVE_SEED=str(seed))
        self.assertEqual((code, report["status"]), (2, "NOT_RUN"))
        self.assertEqual([r["name"] for r in report["checks"][0]["checks"]], ["native", "independent"])

    def test_inventory_matches_platform_and_preserves_child_oracles(self):
        items = {m["module"]: m for m in runner.inventory()}
        self.assertEqual(items["kiso/aot/arm64"]["schedule"]["macos-arm64"]["quick"], "RUN")
        self.assertEqual(items["kiso/aot/macho"]["schedule"]["macos-arm64"]["full"], "RUN")
        self.assertTrue(all(m["schedule"]["linux-amd64"]["quick"] == "SKIP"
                            for m in items.values() if m["engine"] == "native"))

    def test_recursive_delegation_preserves_independent_checks(self):
        parent = dict(targets=["macos-arm64"], suites=["quick", "full"])
        child = dict(covered_by="aot", required_checks=["native"])
        self.assertTrue(runner.delegated(child, {"aot": parent}, "macos-arm64", "quick"))
        child["required_checks"].append("independent")
        self.assertFalse(runner.delegated(child, {"aot": parent}, "macos-arm64", "quick"))
        self.assertFalse(runner.delegated(child, {"aot": parent}, "linux-amd64", "quick"))

    def test_reference_check_cannot_satisfy_native_module(self):
        modules = {"fake": dict(module="fake", targets=["linux-amd64"], suites=["quick"], script="fake.sh")}
        def execute(argv, timeout, env):
            if "/usr/bin/sandbox-exec" in argv:
                Path(argv[-1]).write_bytes(bytes.fromhex("cffaedfe0c0000010000000002000000") + bytes(16))
            elif argv[0] != "/usr/bin/codesign":
                Path(env["MIO_CI_CHECKS"]).write_text('{"name":"native","kind":"go","layer":"supplementary","status":"PASS"}\n')
            return 0, b"", b"", "PASS", "", 1
        with tempfile.TemporaryDirectory() as directory:
            seed = Path(directory) / "seed"
            seed.write_bytes(b"seed")
            with patch.object(runner, "SEED_SHA256", runner.hashlib.sha256(b"seed").hexdigest()):
                code, report = self.dispatch(modules, execute=execute, MIO_NATIVE_SEED=str(seed))
        self.assertEqual((code, report["status"]), (2, "NOT_RUN"))

    def test_required_go_skip_cannot_hide_behind_passing_test(self):
        events = [dict(Package="p", Test="TestOK", Action="pass"), dict(Package="p", Test="TestRequired", Action="skip")]
        data = b"\n".join(json.dumps(e).encode() for e in events)
        self.assertEqual(runner.assess("go", 0, data, "PASS", "")[0], "PASS")
        self.assertEqual(runner.assess("go-required", 0, data, "PASS", "")[0], "NOT_RUN")
        package_skip = json.dumps(dict(Package="other", Action="skip")).encode()
        self.assertEqual(runner.assess("go-required", 0, data.splitlines()[0] + b"\n" + package_skip, "PASS", "")[0], "NOT_RUN")

    def test_missing_required_check_and_skip_are_not_success(self):
        modules = {"fake": dict(module="fake", engine="infrastructure", targets=["linux-amd64"], suites=["quick"], script="fake.sh", required_checks=["required"])}
        for records in ([dict(name="other", status="PASS")], [dict(name="required", status="SKIP"), dict(name="other", status="PASS")]):
            def execute(argv, timeout, env):
                Path(env["MIO_CI_CHECKS"]).write_text("".join(json.dumps(r) + "\n" for r in records))
                return 0, b"", b"", "PASS", "", 1
            code, report = self.dispatch(modules, execute=execute)
            self.assertEqual((code, report["status"]), (2, "NOT_RUN"))

    def test_quick_documentation_scope_is_explicit_skip(self):
        result = plan.select(["docs/testing.md", "CONTRIBUTING.md"], runner.discover())
        self.assertEqual(result["mode"], "documentation")
        self.assertEqual((result["native_modules"], result["reference_modules"]), ([], []))
        gate = plan.gate(result, "success", "skipped", "skipped", "skipped", "skipped")
        self.assertEqual(gate["status"], "PASS")
        self.assertTrue(gate["docs_only"])
        self.assertEqual(result["infrastructure_modules"], [])
        self.assertEqual([c["status"] for c in gate["checks"]], ["PASS", "SKIP", "SKIP", "SKIP", "SKIP"])
        self.assertEqual(plan.gate(result, "success", "skipped", "skipped", "skipped", "failure")["status"], "FAIL")
        self.assertEqual(plan.gate(result, "failure", "skipped", "skipped")["status"], "FAIL")

    def test_ci_routes_real_paths_and_gates_quick_jobs(self):
        root = HERE.parents[1]
        cases = (
            ("docs", ("docs/testing.md", ".github/ISSUE_TEMPLATE/config.yml", "LICENSE"), (), "", False, False),
            ("Darwin toolkit", ("selfhost/trace/check.mio", "selfhost/pipeline/dylib.mio"),
             ("darwin-arm64",), "macos-arm64", False, False),
            ("Linux x86-64", ("selfhost/pipeline/shared_linux.mio", "bunko/kiso/aot/lowerlinux/cabi_sysv.mio"),
             ("linux-amd64",), "linux-amd64", False, False),
            ("Windows x86-64", ("scripts/package_managers/windows.py", "bunko/kiso/aot/lowerwin/lowerwin.mio"),
             ("windows-amd64",), "", False, False),
            ("Darwin Intel", ("bunko/kiso/aot/lowerlinux/darwinabi.mio", ".github/workflows/native-darwin-amd64.yml"),
             ("darwin-amd64",), "", False, False),
            ("ARM64 shared", ("bunko/kiso/aot/lower/worker_roots.mio", "bunko/kiso/aot/lower/generational.mio"),
             ("darwin-arm64",), "macos-arm64", False, False),
            ("shared frontend", ("selfhost/cli/main.mio", "go.mod"),
             ("darwin-arm64", "linux-amd64"), "linux-amd64", True, False),
            ("Linux ARM64", ("bunko/kiso/aot/linuxarm64/linuxarm64.mio",), ("linux-arm64",), "", False, False),
            ("Windows ARM64", ("bunko/kiso/aot/winarm64/winarm64.mio",), ("windows-arm64",), "", False, False),
            ("packaging", ("scripts/distribution/package.py",), (), "", False, True),
            ("mixed platforms", ("selfhost/pipeline/dylib.mio", "selfhost/pipeline/shared_linux.mio"),
             ("darwin-arm64", "linux-amd64"), "linux-amd64", False, False),
        )
        modules = runner.discover()
        for name, paths, targets, quality, web, distribution in cases:
            with self.subTest(name=name):
                for path in paths:
                    self.assertTrue((root / path).is_file(), path)
                route = plan.path_scope.route(paths)
                self.assertEqual(tuple(route["targets"]), targets)
                self.assertEqual(route["web"], web)
                self.assertEqual(route["distribution"], distribution)
                self.assertEqual(route["bootstrap"], bool(targets))
                self.assertEqual([job["target"] for job in route["followers"]],
                                 [target for target in targets if target in plan.path_scope.FOLLOWERS])
                quick = plan.select(paths, modules, native_verification="deferred")
                self.assertEqual(quick["quality_target"], quality)
                self.assertEqual(bool(quick["macos_modules"]), "darwin-arm64" in targets)
                self.assertEqual(bool(quick["reference_modules"]), "linux-amd64" in targets)
                self.assertFalse(quick["native_modules"])
                required = dict(reference=bool(quick["reference_modules"]),
                                macos=bool(quick["macos_modules"]), quality=bool(quality))
                results = {job: "success" if enabled else "skipped" for job, enabled in required.items()}
                self.assertEqual(plan.gate(quick, "success", "skipped", **results)["status"], "PASS")
                for job, enabled in required.items():
                    if enabled:
                        self.assertNotEqual(
                            plan.gate(quick, "success", "skipped", **dict(results, **{job: "skipped"}))["status"],
                            "PASS",
                        )

    def test_ci_unreliable_scopes_and_qualification_request_all_six(self):
        scope = plan.path_scope
        for paths, event, comprehensive in (
                ([], "pull_request", False), (["README.md"], "merge_group", False),
                ([], "schedule", False), ([], "workflow_dispatch", True)):
            with self.subTest(event=event):
                result = scope.route(paths, event, comprehensive)
                self.assertFalse(result["docs_only"])
                self.assertEqual(set(result["targets"]), set(scope.PLATFORM_PATHS))
                self.assertTrue(result["distribution"])
        self.assertEqual(tuple(scope.route([], "workflow_dispatch")["targets"]), scope.PRIMARY)

    def test_pr_git_diff_reports_both_sides_of_renames_and_rejects_wrong_base(self):
        scope = plan.path_scope
        with tempfile.TemporaryDirectory() as directory, patch.object(scope, "ROOT", Path(directory)):
            def git(*args):
                return subprocess.check_output(["git", *args], cwd=directory, stderr=subprocess.DEVNULL).decode().strip()

            git("init", "-q", "-b", "main")
            git("config", "user.name", "CI test")
            git("config", "user.email", "ci@example.test")
            git("config", "commit.gpgsign", "false")
            src = Path(directory) / "compiler.mio"
            src.write_text("source")
            git("add", ".")
            git("commit", "-qm", "base")
            base = git("rev-parse", "HEAD")
            git("switch", "-qc", "pr")
            git("mv", "compiler.mio", "README.md")
            git("commit", "-qm", "move source")
            git("switch", "-q", "main")
            git("merge", "-q", "--no-ff", "pr")
            head = git("rev-parse", "HEAD")
            self.assertEqual(set(scope.changed_paths(base, head)), {"compiler.mio", "README.md"})
            self.assertFalse(scope.route(scope.changed_paths(base, head))["docs_only"])
            with self.assertRaises(ValueError):
                scope.changed_paths(head, head)

    def test_quick_test_only_scope_keeps_core_and_affected_package(self):
        result = plan.select(["bunko/kiso/math/math_test.mio"], runner.discover())
        self.assertEqual(result["mode"], "module-tests")
        self.assertEqual(set(result["native_modules"]), {"core", "kiso/math"})
        self.assertEqual(result["reference_modules"], ["go-reference"])
        self.assertFalse(result["native_needs_go"])

    def test_quick_critical_unknown_and_source_changes_fall_back(self):
        modules = runner.discover()
        complete = set(plan.select([], modules)["native_modules"])
        for path in ("selfhost/pipeline/compiler.mio", "bunko/kiso/runtime/gc/mock_test.mio",
                     "bunko/kiso/math/math.mio",
                     "bunko/kiso/math/ci-module.json", "go.mod", ".github/workflows/ci-pr.yml",
                     "bunko/kiso/new/removed_test.mio", "unknown.file"):
            with self.subTest(path=path):
                result = plan.select([path], modules)
                self.assertEqual(result["mode"], "full-quick")
                self.assertEqual(set(result["native_modules"]), complete)
        result = plan.select(["docs/testing.md"], modules, "diff unavailable")
        self.assertEqual(result["mode"], "full-quick")

    def test_new_modules_are_included_without_central_registration(self):
        modules = runner.discover()
        modules["new-native"] = dict(module="new-native", targets=["macos-arm64"], suites=["quick"], script="new/test.sh")
        modules["new-reference"] = dict(module="new-reference", engine="reference", targets=["linux-amd64"], suites=["quick"], script="new/test.sh")
        result = plan.select(["new/source.file"], modules)
        self.assertIn("new-native", result["native_modules"])
        self.assertIn("new-reference", result["reference_modules"])

    def test_diff_failure_never_becomes_docs_only(self):
        with patch.object(plan.path_scope, "changed_paths", side_effect=subprocess.CalledProcessError(1, "git diff")):
            result = plan.make_plan("base", "head")
        self.assertEqual(result["mode"], "full-quick")
        self.assertIn("unavailable", result["reason"])

    def test_required_quick_job_cannot_skip_cancel_or_fail_to_green(self):
        result = plan.select(["go.mod"], runner.discover())
        for job_result in ("skipped", "cancelled", "failure", "", "pending"):
            with self.subTest(result=job_result):
                self.assertNotEqual(plan.gate(result, "success", job_result, "success", quality="success")["status"], "PASS")
                self.assertNotEqual(plan.gate(result, job_result, "success", "success", quality="success")["status"], "PASS")
                self.assertNotEqual(plan.gate(result, "success", "success", job_result, quality="success")["status"], "PASS")
        self.assertEqual(plan.gate(result, "success", "skipped", "success", quality="success")["status"], "NOT_RUN")
        self.assertEqual(plan.gate(result, "success", "success", "success", quality="success")["status"], "PASS")
        with self.assertRaises(ValueError):
            plan.gate({}, "success", "success", "success")

    def test_multi_module_failure_does_not_hide_other_module(self):
        modules = {name: dict(module=name, engine="infrastructure", targets=["linux-amd64"], suites=["quick"], script="fake.sh") for name in ("one", "two")}
        def execute(argv, timeout, env):
            state = "FAIL" if env["MIO_CI_MODULE_DIR"].endswith("one") else "PASS"
            Path(env["MIO_CI_CHECKS"]).write_text(json.dumps(dict(name="check", status=state)) + "\n")
            return 1 if state == "FAIL" else 0, b"", b"", state, "", 1
        code, report = self.dispatch(modules, selected="one,two", execute=execute)
        self.assertEqual((code, report["status"]), (1, "FAIL"))
        self.assertEqual([m["status"] for m in report["checks"]], ["FAIL", "PASS"])
        code, report = self.dispatch(modules, selected="one,missing", execute=execute)
        self.assertEqual((code, report["status"]), (2, "NOT_RUN"))

    def test_successful_job_still_requires_scope_and_source_evidence(self):
        report = dict(status="PASS", exit_code=0, suite="quick", target="macos-arm64",
                      source_revision="current", selected_modules=["core"], checks=[dict(module="core", status="PASS")])
        with tempfile.TemporaryDirectory() as directory:
            directory = Path(directory)
            self.assertEqual(plan.evidence(directory, ["core"], "macos-arm64", "current")["status"], "NOT_RUN")
            (directory / "report.json").write_text(json.dumps(report))
            self.assertEqual(plan.evidence(directory, ["core"], "macos-arm64", "current")["status"], "PASS")
            self.assertEqual(plan.evidence(directory, ["core", "gc"], "macos-arm64", "current")["status"], "NOT_RUN")
            self.assertEqual(plan.evidence(directory, ["core"], "macos-arm64", "stale")["status"], "NOT_RUN")
            report["checks"][0]["status"] = "SKIP"
            (directory / "report.json").write_text(json.dumps(report))
            self.assertEqual(plan.evidence(directory, ["core"], "macos-arm64", "current")["status"], "NOT_RUN")

    def test_reference_tools_build_lazily_once_per_run(self):
        modules = {name: dict(module=name, engine="reference", targets=["linux-amd64"], suites=["quick"],
                             script="fake.sh", reference_tools=tools) for name, tools in
                   (("one", ["mio"]), ("two", ["mio"]), ("three", ["mio"]))}
        built = []
        def execute(argv, timeout, env):
            if argv[0] == "go":
                built.append(argv[-1])
            else:
                Path(env["MIO_CI_CHECKS"]).write_text('{"name":"reference","status":"PASS"}\n')
            return 0, b"", b"", "PASS", "", 1
        code, report = self.dispatch(modules, execute=execute)
        self.assertEqual((code, report["status"]), (0, "PASS"))
        self.assertEqual(built, ["./cmd/mio"])

    # ---- Native Verification deferral (GitHub-hosted runners have no trusted Native Seed) ----

    def test_native_verification_is_deferred_unless_exactly_enabled(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("MIO_NATIVE_VERIFICATION", None)
            self.assertEqual(plan.native_verification_state(), "deferred")
        for value in ("", "true", "1", "Enabled", "enabled ", "on"):
            self.assertEqual(plan.native_verification_state(value), "deferred", value)
        self.assertEqual(plan.native_verification_state("enabled"), "enabled")

    def test_deferred_quick_plan_runs_only_supplementary_modules_and_records_native_not_run(self):
        modules = runner.discover()
        complete = plan.select(["go.mod"], modules, native_verification="enabled")
        deferred = plan.select(["go.mod"], modules, native_verification="deferred")
        self.assertEqual(deferred["native_modules"], [])
        self.assertEqual(deferred["deferred_native_modules"], complete["native_modules"])
        self.assertIn("go-reference", deferred["macos_modules"])
        for name in deferred["macos_modules"] + deferred["reference_modules"]:
            self.assertNotEqual(modules[name].get("engine", "native"), "native", name)
        statuses = {m["module"]: m for m in deferred["modules"]}
        for name in deferred["deferred_native_modules"]:
            self.assertEqual(statuses[name]["status"], "NOT_RUN")
            self.assertIn("Native Verification is deferred", statuses[name]["reason"])
        self.assertEqual(complete["macos_modules"], [])

    def test_deferred_gate_passes_on_supplementary_checks_but_never_reports_native_pass(self):
        result = plan.select(["go.mod"], runner.discover(), native_verification="deferred")
        report = plan.gate(result, "success", "skipped", "success", "success", quality="success")
        self.assertEqual(report["status"], "PASS")
        self.assertEqual(report["native_verification"]["status"], "NOT_RUN")
        self.assertIn("does not mean Mio native tests passed", report["note"])
        for job_result in ("failure", "cancelled", "skipped", ""):
            self.assertNotEqual(plan.gate(result, "success", "skipped", "success", job_result, quality="success")["status"], "PASS")
            self.assertNotEqual(plan.gate(result, "success", "skipped", job_result, "success", quality="success")["status"], "PASS")
            self.assertNotEqual(plan.gate(result, job_result, "skipped", "success", "success", quality="success")["status"], "PASS")
        self.assertEqual(plan.gate(result, "success", "skipped", "success", "failure", quality="success")["status"], "FAIL")
        # A native job result cannot turn the deferred native state into a pass.
        self.assertEqual(plan.gate(result, "success", "success", "success", "success", quality="success")["native_verification"]["status"], "NOT_RUN")

    def test_enabled_gate_still_requires_the_native_job(self):
        result = plan.select(["go.mod"], runner.discover(), native_verification="enabled")
        self.assertEqual(plan.gate(result, "success", "success", "success", quality="success")["status"], "PASS")
        for job_result in ("skipped", "cancelled", ""):
            self.assertEqual(plan.gate(result, "success", job_result, "success", quality="success")["status"], "NOT_RUN")
        self.assertEqual(plan.gate(result, "success", "failure", "success", quality="success")["status"], "FAIL")
        self.assertEqual(plan.gate(result, "success", "success", "success", quality="success")["native_verification"]["status"], "PASS")

    def test_full_plan_defers_native_modules_and_keeps_every_other_module(self):
        modules = runner.discover()
        deferred = plan.full_plan(modules, "deferred")
        enabled = plan.full_plan(modules, "enabled")
        self.assertEqual((enabled["linux_modules"], enabled["macos_modules"]), ("all", "all"))
        self.assertEqual(deferred["native_verification"]["status"], "NOT_RUN")
        self.assertEqual(deferred["deferred_native_modules"], enabled["executed_native_modules"])
        self.assertIn("bootstrap", deferred["deferred_native_modules"])
        for target, field in (("linux-amd64", "linux_modules"), ("macos-arm64", "macos_modules")):
            chosen = deferred[field].split(",")
            expected = [n for n, m in modules.items() if target in m["targets"] and "full" in m["suites"]
                        and m.get("engine", "native") != "native" and not m.get("standalone")]
            self.assertEqual(sorted(chosen), sorted(expected))
            for name in chosen:
                self.assertNotEqual(modules[name].get("engine", "native"), "native")
        self.assertIn("go-reference", deferred["macos_modules"].split(","))

    def test_hosted_workflows_have_no_self_hosted_or_shared_macos_dependency(self):
        root = HERE.parents[1] / ".github" / "workflows"
        texts = {name: (root / name).read_text(encoding="utf-8") for name in ("ci-pr.yml", "ci-full.yml", "release.yml")}
        for name in ("ci-pr.yml", "ci-full.yml"):
            text = texts[name]
            for forbidden in ("self-hosted", "mio-native", "MIO_PR_RUNNER_READY", "ci-resource-macos-arm64-shared"):
                self.assertNotIn(forbidden, text, name + " contains " + forbidden)
            self.assertIn("macos-15", text)
        # Release keeps its strict persistent-host pipeline.
        self.assertIn("self-hosted", texts["release.yml"])
        self.assertIn("MIO_NATIVE_SEED", texts["release.yml"])

    def check_workflow_artifacts(self, text, optional_uploads=()):
        import re

        steps = re.split(r"(?m)^ +-(?: |$)", text)
        seen = set()
        for step in steps:
            if "continue-on-error:" in step:
                self.assertTrue(step.startswith("uses: actions/upload-artifact@v4\n"), step)
            if not step.startswith("uses: actions/upload-artifact@v4\n"):
                continue
            name = re.search(r"(?m)^ +name: (.+)$", step)[1]
            self.assertNotIn(name, seen)
            seen.add(name)
            self.assertIn("github.run_id", name)
            if "github.run_attempt" not in name:
                self.assertIn("overwrite: true", step, name)
            if "continue-on-error:" in step:
                self.assertIn(name.split("-${{ github.run_id }}")[0], optional_uploads)
                self.assertIn("continue-on-error: true", step, name)
        self.assertTrue(seen)
        return seen

    def test_workflow_artifact_names_are_unique_and_run_scoped(self):
        import re

        root = HERE.parents[1] / ".github" / "workflows"
        quick = (root / "ci-pr.yml").read_text(encoding="utf-8")
        uploads = self.check_workflow_artifacts(
            quick,
            ("quick-quality", "quick-linux-amd64", "apple-quick-logs",
             "native-ffi-darwin-fixtures", "distribution-diagnostics-darwin-arm64", "quick-gate"),
        )
        downloads = re.findall(r"download-artifact@v4\n(?: +if: .*\n)? +with:\n +name: (.*)\n", quick)
        plans_and_reports = [name for name in downloads if "quick-" in name]
        self.assertEqual(len(plans_and_reports), 5)
        for name in plans_and_reports:
            self.assertNotIn("github.run_attempt", name)
            if "'quick-quality-report'" in name:
                for artifact in ("quick-quality-report", "quick-apple-quality-report"):
                    self.assertIn(artifact + "-${{ github.run_id }}", uploads)
            else:
                self.assertIn(name, uploads)

        full = (root / "ci-full.yml").read_text(encoding="utf-8")
        self.check_workflow_artifacts(full)

    # ---- Full-run failures observed on GitHub-hosted runners (run 41825096644) ----

    def test_timeout_kill_survives_macos_eperm_for_zombie_only_groups(self):
        # macOS answers EPERM instead of ESRCH when only unreaped zombies remain in the process group.
        real = os.killpg
        calls = []
        def killpg(group, number):
            calls.append(number)
            real(group, number)
            if number == runner.signal.SIGKILL:
                raise PermissionError(1, "Operation not permitted")
        with patch.object(runner.os, "killpg", side_effect=killpg), patch.dict(os.environ, {"MIO_CI_CHECKS": "x"}):
            code, _, _, status, reason, _ = runner.execute([sys.executable, "-c", "import time; time.sleep(30)"], 0.2)
        self.assertEqual((status, reason), ("FAIL", "timeout"))
        self.assertEqual(calls[0], runner.signal.SIGTERM)

    def test_go_checks_do_not_inherit_the_harness_only_library_root(self):
        with patch.dict(os.environ, {"MIO_BUNKO": "/repo/bunko", "KEEP": "1"}):
            for kind in ("go", "go-required"):
                environment = runner.check_environment(kind)
                self.assertNotIn("MIO_BUNKO", environment)
                self.assertEqual(environment["KEEP"], "1")
            for kind in ("mio", "command"):
                self.assertIsNone(runner.check_environment(kind))

    def test_standalone_module_is_not_part_of_all_but_stays_selectable(self):
        modules = {"a": dict(module="a", engine="infrastructure", targets=["linux-amd64"], suites=["full"], script="a.sh"),
                   "long": dict(module="long", engine="reference", targets=["linux-amd64"], suites=["full"], script="long.sh",
                                reference_tools=[], standalone=True)}
        executed = []
        def execute(argv, timeout, env):
            executed.append(argv[1])
            Path(env["MIO_CI_CHECKS"]).write_text('{"name":"check","status":"PASS"}\n')
            return 0, b"", b"", "PASS", "", 1
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, MIO_CI_RESULTS=directory), \
             patch.object(runner, "discover", return_value=modules), \
             patch.object(runner.platform, "system", return_value="Linux"), \
             patch.object(runner.platform, "machine", return_value="x86_64"), \
             patch.object(runner.shutil, "which", return_value="tool"), \
             patch.object(runner, "execute", side_effect=execute):
            self.assertEqual(runner.run(["linux-amd64", "all", "full"]), 0)
            report = json.loads(sorted(Path(directory).glob("*/report.json"))[-1].read_text())
            states = {item["module"]: item for item in report["checks"]}
            self.assertEqual(states["long"]["status"], "SKIP")
            self.assertIn("standalone", states["long"]["reason"])
            self.assertNotIn("long.sh", executed)
            self.assertEqual(runner.run(["linux-amd64", "long", "full"]), 0)
            self.assertIn("long.sh", executed)

    def test_bootstrap_has_its_own_job_and_module_and_leaves_the_repository_check(self):
        root = HERE.parents[1]
        modules = runner.discover()
        module = modules["go-bootstrap-reference"]
        self.assertTrue(module["standalone"])
        self.assertEqual(module["suites"], ["full"])
        self.assertEqual(sorted(module["targets"]), ["linux-amd64", "macos-arm64"])
        self.assertGreaterEqual(module["module_timeout"], 3 * 3600)
        script = (root / "internal" / "bootstrap-reference" / "test.sh").read_text(encoding="utf-8")
        self.assertIn("./selfhost/bootstrap", script)
        self.assertIn("-timeout 175m", script)
        shared = (root / "internal" / "test.sh").read_text(encoding="utf-8")
        self.assertIn("grep -v '^Mio/selfhost/bootstrap$'", shared)
        # macos-arm64 runs the module under the system bash 3.2: no bash 4 builtins.
        self.assertNotIn("mapfile", shared)
        self.assertNotIn("readarray", shared)
        self.assertNotIn("go test -json -p 2 ./... ", shared)
        workflow = (root / ".github" / "workflows" / "ci-full.yml").read_text(encoding="utf-8")
        self.assertIn("go-bootstrap-reference full", workflow)
        self.assertIn("timeout-minutes: 210", workflow)
        plan_result = plan.full_plan(modules, "deferred")
        self.assertNotIn("go-bootstrap-reference", plan_result["linux_modules"].split(","))
        self.assertNotIn("go-bootstrap-reference", plan_result["macos_modules"].split(","))
        self.assertIn("go-bootstrap-reference", plan_result["standalone_modules"]["linux-amd64"])

    def test_go_aot_backends_and_their_modules_are_gone(self):
        # Mio-2.1 is self-hosted in pure Mio: no Go program generates native code, and no CI module depends on one.
        root = HERE.parents[1]
        for path in ("internal/aot", "cmd/mochi-aot", "cmd/mochi-aot-audit", "scripts/ci/legacy",
                     "scripts/check-native-aot-fixed-point.py", "scripts/check-native-bootstrap.sh"):
            self.assertFalse((root / path).exists(), path)
        modules = runner.discover()
        for name in ("go-aot-reference", "legacy-bootstrap", "go-aot-linux-amd64", "go-linux-native", "linux-runtime-reference"):
            self.assertNotIn(name, modules)
        for module in modules.values():
            self.assertTrue(set(module.get("reference_tools", ["mio"])) <= {"mio"}, module["module"])

    # ---- Native 3-platform verification (scripts/ci/native_platforms.py, .github/workflows/native.yml) ----

    def test_native_workflow_never_hides_failures_and_names_the_hosted_runners(self):
        root = HERE.parents[1] / ".github" / "workflows"
        text = (root / "native-platforms.yml").read_text(encoding="utf-8")
        for forbidden in ("|| true", "self-hosted", "MIO_NATIVE_SEED"):
            self.assertNotIn(forbidden, text)
        self.assertIn("ubuntu-24.04", text)
        self.assertEqual({job["runner"] for job in plan.path_scope.FOLLOWERS.values()}, {"macos-15", "windows-2025"})
        self.assertIn("needs.scope.outputs.followers", text)
        self.assertIn("needs.scope.outputs.windows_followers", text)
        names = self.check_workflow_artifacts(
            text, ("windows-amd64-dll-results", "linux-compat-${{ strategy.job-index }}", "native-summary"),
        )
        self.assertGreaterEqual(len(names), 4)
        for artifact in names:
            if artifact.startswith(("native-stage-a-", "native-primary-bootstrap-", "native-report-",
                                    "native-compilers-linux-amd64-")):
                self.assertNotIn("github.run_attempt", artifact)
        full = (root / "ci-full.yml").read_text(encoding="utf-8")
        self.assertIn("uses: ./.github/workflows/native.yml", full)

    def native_report(self, directory, target="linux-amd64"):
        return native.Report(target, directory)

    def fake_run(self, text, code=0):
        def run(report, label, argv, **kwargs):
            return code, text, "", 0.1
        return run

    def test_native_run_normalizes_path_environment_and_preserves_removal(self):
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {"REMOVE_ME": "present"}):
            report = self.native_report(directory)
            captured = {}
            def fake_run(argv, **kwargs):
                captured.update(kwargs)
                return subprocess.CompletedProcess(argv, 0, b"", b"")
            with patch.object(native.subprocess, "run", side_effect=fake_run):
                native.run(report, "environment", ["true"],
                           env={"MIO_BUNKO": Path("/tmp/bunko"), "SECOND": Path("/tmp/second"), "REMOVE_ME": None})
            self.assertEqual(captured["env"]["MIO_BUNKO"], "/tmp/bunko")
            self.assertEqual(captured["env"]["SECOND"], "/tmp/second")
            self.assertNotIn("REMOVE_ME", captured["env"])

    def test_native_mio_test_never_counts_a_skip_as_a_pass(self):
        skipped = "--- SKIP: test_x (0.1s)\n    skipped: Mach-O test image needs a macOS ARM64 host\nTests complete: 0 passed, 0 failed\nTests skipped: 1\n"
        with tempfile.TemporaryDirectory() as directory, patch.object(native, "test_packages", return_value=["pkg"]):
            report = self.native_report(directory)
            with patch.object(native, "run", side_effect=self.fake_run(skipped)):
                native.native_mio_test(report, "mio", skips_allowed=True)
            self.assertEqual([(c["status"], c["required"]) for c in report.checks], [("SKIP", False)])
            self.assertIn("macOS ARM64", report.checks[0]["reason"])
            report = self.native_report(directory, "darwin-arm64")
            with patch.object(native, "run", side_effect=self.fake_run(skipped)):
                self.assertFalse(native.native_mio_test(report, "mio", skips_allowed=False) and report.data["status"] == "PASS")
            self.assertEqual(report.data["status"], "FAIL")

    def test_native_mio_test_requires_a_complete_passing_summary(self):
        cases = [("Tests complete: 3 passed, 0 failed\n", 0, "PASS"), ("Tests complete: 2 passed, 1 failed\n", 1, "FAIL"),
                 ("compilation failed\n", 1, "FAIL"), ("", 0, "FAIL"), ("Tests complete: 0 passed, 0 failed\n", 0, "FAIL")]
        for text, code, expected in cases:
            with tempfile.TemporaryDirectory() as directory, patch.object(native, "test_packages", return_value=["pkg"]):
                report = self.native_report(directory)
                with patch.object(native, "run", side_effect=self.fake_run(text, code)):
                    native.native_mio_test(report, "mio", skips_allowed=True)
                self.assertEqual(report.checks[0]["status"], expected, text)

    def test_batch_test_targets_partitions_clean_subtrees_for_all_targets(self):
        all_pkgs = native.test_packages()
        for target in native.TARGETS.values():
            with self.subTest(target=target):
                eligible = [p for p in all_pkgs
                            if not native.TARGET_ONLY_PACKAGES.get(p) or target in native.TARGET_ONLY_PACKAGES[p]]
                ineligible = set(all_pkgs) - set(eligible)
                batches = native.batch_test_targets(all_pkgs, eligible)
                covered = [pkg for _, pkgs in batches for pkg in pkgs]
                self.assertEqual(sorted(covered), sorted(eligible))
                self.assertEqual(len(covered), len(set(covered)))
                for arg, pkgs in batches:
                    if arg.endswith("/..."):
                        prefix = arg[:-4]
                        self.assertGreaterEqual(len(pkgs), 2)
                        for bad in ineligible:
                            self.assertFalse(bad == prefix or bad.startswith(prefix + "/"), (target, arg, bad))
                    else:
                        self.assertEqual(pkgs, [arg])
        linux_batches = dict(native.batch_test_targets(all_pkgs, all_pkgs))
        self.assertEqual(set(linux_batches), {"bunko/...", "selfhost/..."})

    def test_native_mio_test_batched_json_records_per_package_results(self):
        pkgs = ["bunko/a", "bunko/b", "bunko/c", "bunko/d"]
        payload = {
            "schema_version": 1,
            "packages": [
                {"path": "bunko/a", "status": "passed", "tests": [{"name": "t1", "status": "passed", "duration_ms": 120}]},
                {"path": "bunko/b", "status": "passed", "tests": [
                    {"name": "t1", "status": "passed", "duration_ms": 50},
                    {"name": "t2", "status": "skipped", "skip_reason": "macOS only", "duration_ms": 0},
                ]},
                {"path": "bunko/c", "status": "failed", "tests": [
                    {"name": "t1", "status": "failed", "failures": [{"code": "E0602", "message": "boom"}], "duration_ms": 30},
                ]},
                # bunko/d intentionally omitted to verify missing packages fail closed
            ],
            "summary": {"status": "failed", "passed": 2, "failed": 1, "duration_ms": 200},
        }
        seen_argv = []
        def fake_batch(report, label, argv, **kwargs):
            seen_argv.append(argv)
            return 1, json.dumps(payload), "", 0.2
        with tempfile.TemporaryDirectory() as directory, patch.object(native, "test_packages", return_value=pkgs), \
             patch.dict(os.environ, {"MIO_TEST_JOBS": "4"}):
            report = self.native_report(directory, "linux-amd64")
            with patch.object(native, "run", side_effect=fake_batch):
                ok = native.native_mio_test(report, "mio", skips_allowed=True, target="linux-amd64")
            self.assertFalse(ok)
            self.assertEqual(len(seen_argv), 1)
            self.assertIn("bunko/...", seen_argv[0])
            self.assertIn("-j=4", seen_argv[0])
            self.assertIn("--format=json", seen_argv[0])
            by_name = {c["name"]: c for c in report.checks}
            self.assertEqual(by_name["mio-test bunko/a"]["status"], "PASS")
            self.assertEqual(by_name["mio-test bunko/b"]["status"], "SKIP")
            self.assertFalse(by_name["mio-test bunko/b"]["required"])
            self.assertEqual(by_name["mio-test bunko/b (non-skipped)"]["status"], "PASS")
            self.assertEqual(by_name["mio-test bunko/c"]["status"], "FAIL")
            self.assertIn("boom", by_name["mio-test bunko/c"]["reason"])
            self.assertEqual(by_name["mio-test bunko/d"]["status"], "FAIL")
            self.assertIn("missing", by_name["mio-test bunko/d"]["reason"])
            # When skips_allowed=False (darwin-arm64), a skipped package is a required FAIL.
            report2 = self.native_report(directory, "darwin-arm64")
            with patch.object(native, "run", side_effect=fake_batch):
                native.native_mio_test(report2, "mio", skips_allowed=False, target="darwin-arm64")
            by_name2 = {c["name"]: c for c in report2.checks}
            self.assertEqual(by_name2["mio-test bunko/b"]["status"], "FAIL")
            self.assertTrue(by_name2["mio-test bunko/b"]["required"])
            # Invalid JSON fails every package in the batch.
            report3 = self.native_report(directory, "linux-amd64")
            with patch.object(native, "run", side_effect=self.fake_run("not-json", 2)):
                self.assertFalse(native.native_mio_test(report3, "mio", skips_allowed=True, target="linux-amd64"))
            self.assertEqual([c["status"] for c in report3.checks], ["FAIL"] * len(pkgs))

    def test_native_report_selection_uses_latest_attempt_per_target(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for target, run_id, attempt in (
                ("linux-amd64", 123, 1),
                ("windows-amd64", 123, 1),
                ("darwin-arm64", 123, 2),
                ("darwin-arm64", 123, 10),
                ("darwin-arm64", 456, 11),
            ):
                artifact = root / f"native-report-{target}-{run_id}-{attempt}"
                artifact.mkdir()
                (artifact / "report.json").write_text(str(attempt))
                (artifact / "runtime-abi").mkdir()
            # A newer incomplete artifact must not reuse an older passing report.
            (root / "native-report-linux-amd64-123-10").mkdir()
            output = root / "selected"
            args = type("Args", (), dict(reports=root, output=output, run_id=123))
            self.assertEqual(native.select_reports(args), 0)
            darwin = output / "native-report-darwin-arm64"
            self.assertEqual((darwin / "report.json").read_text(), "10")
            self.assertTrue((darwin / "runtime-abi").is_dir())
            self.assertEqual((output / "native-report-windows-amd64" / "report.json").read_text(), "1")
            self.assertFalse((output / "native-report-linux-amd64" / "report.json").exists())

    def test_bunko_matrix_uses_darwin_dylib_verdict(self):
        with tempfile.TemporaryDirectory() as directory:
            report = Path(directory) / "report.json"
            ffi = next(row for row in bunko_matrix.build_inventory()
                       if row["module"] == "kiso/ffi/darwin" and row["function"] == "open")
            for status in ("PASS", "FAIL", "NOT_RUN"):
                with self.subTest(status=status):
                    report.write_text(json.dumps({
                        "target": "darwin-arm64",
                        "checks": [{"name": "darwin-dylib", "status": status}],
                    }))
                    results = bunko_matrix.load_reports(directory)
                    verdict, _ = bunko_matrix.verdict(ffi, "darwin-arm64", results["darwin-arm64"])
                    self.assertEqual(verdict, "UNVERIFIED" if status == "NOT_RUN" else status)

    def test_native_summary_fails_on_missing_or_failed_platform_reports(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(native, "source_revision", return_value="a" * 40):
            reports = Path(directory) / "reports"
            for target, status in (("linux-amd64", "PASS"), ("darwin-arm64", "PASS")):
                report = native.Report(target, reports / ("native-report-" + target))
                report.check("x", status, "native")
            args = type("Args", (), dict(reports=str(reports), output=str(Path(directory) / "out"), run_examples=False, targets=""))
            self.assertEqual(native.summary(args), 1)  # windows-amd64 is missing: NOT_RUN, never PASS
            report = native.Report("windows-amd64", reports / "native-report-windows-amd64")
            report.check("x", "PASS", "native")
            report.check("reference", "PASS", "reference-vm")
            report.check("mio-test", "NOT_APPLICABLE", "native", "no spawn", required=False)
            self.assertEqual(native.summary(args), 0)
            summary_text = (Path(args.output) / "native-summary.md").read_text()
            self.assertIn("optional checks", summary_text)
            self.assertIn("| windows-amd64 | reference-vm | PASS 1 |", summary_text)
            self.assertIn("| windows-amd64 | native | NOT_APPLICABLE 1, PASS 1 |", summary_text)
            self.assertIn("NOT_APPLICABLE (native, optional)", summary_text)
            args.run_examples = True
            self.assertEqual(native.summary(args), 1)  # examples were required but absent
            args.run_examples = False
            report.check("y", "NOT_RUN", "native", "missing")
            self.assertEqual(native.summary(args), 1)
            for data in json.loads((Path(directory) / "out" / "native-summary.json").read_text())["targets"].values():
                self.assertEqual(data["seed"]["status"], "NOT_RUN")
            # The six-target Native workflow requires a report from every new target as well: a missing one is NOT_RUN, never PASS.
            args.targets = "linux-amd64,darwin-arm64,windows-amd64,linux-arm64,darwin-amd64,windows-arm64"
            report = native.Report("windows-amd64", reports / "native-report-windows-amd64")
            report.check("x", "PASS", "native")
            self.assertEqual(native.summary(args), 1)
            for target in ("linux-arm64", "darwin-amd64", "windows-arm64"):
                new = native.Report(target, reports / ("native-report-" + target))
                new.check("x", "PASS", "native")
                if target != "windows-arm64":
                    self.assertEqual(native.summary(args), 1)  # still missing one
            self.assertEqual(native.summary(args), 0)

    def test_release_summary_rejects_a_passing_smoke_report(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(native, "source_revision", return_value="a" * 40):
            root = Path(directory)
            reports = root / "reports"
            report = native.Report("windows-arm64", reports / "windows")
            report.data["profile"] = "smoke"
            report.check("cli-hello", "PASS", "native")
            report.check("comprehensive-native-suite", "NOT_RUN", "native", required=False)
            args = argparse.Namespace(reports=reports, output=root / "out", run_examples=False,
                                      targets="windows-arm64", expect_profile=["windows-arm64=smoke"])
            self.assertEqual(native.summary(args), 0)
            args.expect_profile = ["windows-arm64=full"]
            self.assertEqual(native.summary(args), 1)
            evidence = json.loads((args.output / "native-summary.json").read_text())
            self.assertIn("report-evidence", evidence["targets"]["windows-arm64"]["failed_required"])

    def test_primary_bootstrap_checkpoint_rejects_a_changed_compiler(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(native, "source_revision", return_value="a" * 40):
            report = native.Report("linux-amd64", directory)
            report.data["profile"] = "bootstrap"
            work = Path(directory) / "work"
            work.mkdir()
            for name in "ABCD":
                for path, key in ((work / ("mio-" + name), "cli-" + name),
                                  (work / ("compiler-" + name), "compiler-" + name)):
                    path.write_bytes(b"fixture")
                    report.hashes[key] = native.sha256(path)
            report.check("cli-fixed-point", "PASS", "native")
            shutil.copyfile(report.output / "report.json", report.output / "bootstrap-report.json")
            resumed = native.Report("linux-amd64", directory)
            self.assertEqual(native.resume_primary(resumed, work), work / "mio-B")
            self.assertEqual(resumed.checks[-1]["status"], "PASS")
            (work / "mio-B").write_bytes(b"changed")
            with self.assertRaisesRegex(ValueError, "hash mismatch"):
                native.resume_primary(native.Report("linux-amd64", directory), work)

    def test_native_summary_rejects_stale_or_empty_platform_evidence(self):
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, GITHUB_RUN_ID="123"), \
             patch.object(native, "source_revision", return_value="a" * 40):
            root = Path(directory)
            reports = root / "reports"
            report = native.Report("linux-amd64", reports / "native-report-linux-amd64")
            args = type("Args", (), dict(reports=reports, output=root / "out",
                                         run_examples=False, targets="linux-amd64"))
            report.check("optional-diagnostic", "PASS", "native", required=False)
            self.assertEqual(native.summary(args), 1)
            report.check("native-execution", "PASS", "native")
            self.assertEqual(native.summary(args), 0)
            actual_sha = report.data["source_sha"]
            report.data["source_sha"] = "0" * 40
            report.save()
            self.assertEqual(native.summary(args), 1)
            report.data["source_sha"] = actual_sha
            report.data["run"]["id"] = "122"
            report.save()
            self.assertEqual(native.summary(args), 1)

    def test_distribution_native_summary_requires_successful_follower_jobs(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(native, "source_revision", return_value="a" * 40):
            root = Path(directory)
            reports = root / "reports"
            for target in ("linux-amd64", "darwin-arm64", "windows-amd64"):
                report = native.Report(target, reports / ("native-report-" + target))
                report.check("native-execution", "PASS", "native")
            args = type("Args", (), dict(reports=reports, output=root / "out", run_examples=False, targets=""))
            for job_result in ("success", "failure", "cancelled", "skipped"):
                with self.subTest(job_result=job_result), patch.dict(
                    os.environ, NATIVE_LINUX_JOB_RESULT="success", NATIVE_DARWIN_ARM64_JOB_RESULT=job_result,
                    NATIVE_WINDOWS_AMD64_JOB_RESULT="success",
                ):
                    self.assertEqual(native.summary(args), 0 if job_result == "success" else 1)

    def test_native_operation_ids_are_unique(self):
        """Socket, thread and (future) async native operations share one id space: a duplicate would silently dispatch to the wrong routine."""
        import re
        text = (HERE.parents[1] / "bunko/kiso/aot/lower/nativefs/nativefs.mio").read_text(encoding="utf-8")
        body = text.split("koukai waza operation", 1)[1].split("koukai waza parameter_count", 1)[0]
        named = re.findall(r'name == "(\$mma::[^"]+)"\) \{ kaesu (\d+); \}', body)
        keys = [key for key, _ in named]
        ids = [int(number) for _, number in named]
        self.assertEqual(len(keys), len(set(keys)), "a binding key is mapped twice")
        self.assertEqual(len(ids), len(set(ids)), "two native operations share an id")
        self.assertTrue({41, 42, 43, 44, 45, 46, 47, 48, 49, 50, 51} <= set(ids), "the thread operations 41-51 must all be present")

    def test_linux_control_word_allocator_bounds_count_before_scaling(self):
        source = (HERE.parents[1] / "bunko/kiso/aot/lowerlinux/mutators.mio").read_text(encoding="utf-8")
        allocation = source.split('x86_64.label(code, "rt.words_new");', 1)[1]
        before_scaling = allocation.split("x86_64.shl_ri", 1)[0]
        self.assertRegex(before_scaling, r'x86_64\.cmp_ri\(code, x86_64\.rdi, 65536 / 8\);\s*'
                         r'x86_64\.jcc\(code, x86_64\.cc_a, "rt\.words_new\.toobig"\);')

    def test_linux_arm64_threads_run_the_native_suites(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            report = native.Report("linux-arm64", root / "report")
            cli = Path("mio")
            work = root / "work"
            with patch.object(native, "darwin_thread_core") as core, \
                 patch.object(native, "darwin_thread_programs") as programs, \
                 patch.object(native, "darwin_thread_faults") as faults, \
                 patch.object(native, "run") as run:
                native.thread_checks(report, cli, report.target, work)
            core.assert_called_once_with(report, cli, work / "core", target="linux-arm64")
            programs.assert_called_once_with(report, cli, work / "programs", target="linux-arm64")
            faults.assert_called_once_with(report, cli, work / "faults", target="linux-arm64")
            run.assert_not_called()

    def test_darwin_amd64_threads_run_the_native_suites(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            report = native.Report("darwin-amd64", root / "report")
            cli = Path("mio")
            work = root / "work"
            with patch.object(native, "darwin_thread_core") as core, \
                 patch.object(native, "darwin_thread_programs") as programs:
                native.thread_checks(report, cli, report.target, work)
            core.assert_called_once_with(report, cli, work / "core", target=report.target)
            programs.assert_called_once_with(report, cli, work / "programs", target=report.target)

    def test_windows_arm64_threads_run_the_native_suites(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            report = native.Report("windows-arm64", root / "report")
            cli = Path("mio")
            work = root / "work"
            with patch.object(native, "darwin_thread_core") as core, \
                 patch.object(native, "darwin_thread_programs") as programs:
                native.thread_checks(report, cli, report.target, work)
            core.assert_called_once_with(report, cli, work / "core", target=report.target)
            programs.assert_called_once_with(report, cli, work / "programs", target=report.target)

    def test_unsupported_thread_target_requires_explicit_compiler_diagnostic(self):
        diagnostic = "error[E0401]: E_LOWER UNSUPPORTED_THREADS_TARGET"
        for target in ("windows-amd64",):
            for exit_code, stderr, artifact, expected in (
                (1, diagnostic, False, "PASS"),
                (1, diagnostic, True, "FAIL"),
                (1, "cannot read source", False, "FAIL"),
                (None, "", False, "FAIL"),
                (0, "", True, "FAIL"),
            ):
                with self.subTest(target=target, exit_code=exit_code, stderr=stderr, artifact=artifact), tempfile.TemporaryDirectory() as directory:
                    root = Path(directory)
                    report = native.Report(target, root / "report")
                    work = root / "work"
                    if artifact:
                        work.mkdir()
                        (work / ("thread-program" + native.EXE.get(target, ""))).touch()
                    with patch.object(native, "run", return_value=(exit_code, "", stderr, 0)):
                        native.thread_checks(report, Path("mio"), report.target, work)
                    self.assertEqual(report.checks[-1]["status"], expected)

    def test_parity_matrix_is_complete_and_honest(self):
        """docs/parity/matrix.json has one entry per platform and feature, and VALIDATED_BY_CI always cites passing checks."""
        import parity_matrix
        document = parity_matrix.load()
        self.assertEqual(parity_matrix.problems(document), [])
        # honesty rules reject a validated entry without evidence and an unsupported one without a reason
        broken = json.loads(json.dumps(document))
        broken["entries"][0]["ci_evidence"] = {}
        broken["entries"][-1].update(status="UNSUPPORTED", limitations="", next_action="")
        self.assertGreaterEqual(len(parity_matrix.problems(broken)), 2)
        # the rendered table is the committed one
        self.assertEqual(parity_matrix.render(document), (HERE.parents[1] / "docs/parity/README.md").read_text(encoding="utf-8"))

class ThreadBenchmarkEvidenceTests(unittest.TestCase):
    complete = "start_join,1,20000\nfan_join,1,6400\npingpong,1,20000\nmpmc,1,400000\nalloc_1,1,2000000\nalloc_2,1,4000000\nalloc_4,1,8000000\n"

    def test_instrumented_summary_checks_missing_and_incomplete_evidence(self):
        for bad_probe in (None, "PARTIAL", "missing"):
            with self.subTest(bad_probe=bad_probe), tempfile.TemporaryDirectory() as directory:
                report = native.Report("darwin-arm64", Path(directory) / "native")
                if bad_probe != "missing":
                    path = report.logs / "thread-observe" / "report.json"
                    path.parent.mkdir()
                    phases = {
                        phase: {"contenders": {
                            label: {"status": "COMPLETE", "runs": [
                                {"status": "COMPLETE", "observation": {"gc.gc_count": 1}},
                            ]}
                            for label in ("observed", "observed-noretention")
                        }}
                        for phase in ("alloc_1", "alloc_2", "pingpong", "mpmc_probe")
                    }
                    if bad_probe:
                        probe = phases["mpmc_probe"]["contenders"]["observed"]
                        probe.update(status=bad_probe, runs=[{"status": bad_probe}])
                    path.write_text(json.dumps({"phases": phases}))
                with patch.object(native, "run", return_value=(0, "", "", 0)):
                    native.darwin_thread_observe(report, Path("mio"), Path(directory) / "work")
                self.assertEqual(report.checks[-1]["status"], "FAIL" if bad_probe else "PASS")

    @unittest.skipUnless(hasattr(os, "wait4"), "requires POSIX child accounting")
    def test_slow_sampling_cannot_hide_a_benchmark_timeout(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            image = root / "image"
            image.write_text("#!/bin/sh\nexec sleep 0.6\n")
            image.chmod(0o755)
            sampler = root / "sampler"
            sampler.write_text("#!/bin/sh\nexec sleep 0.8\n")
            sampler.chmod(0o755)
            with patch.object(thread_bench, "SAMPLE", sampler):
                result = thread_bench.run_once(image, 0.3, 0.05, root / "sample.txt")
            self.assertTrue(result["timed_out"], result)
            self.assertIsNone(result["exit"])

    @unittest.skipUnless(hasattr(os, "wait4"), "requires POSIX child accounting")
    def test_late_reap_is_not_a_completed_sample(self):
        with tempfile.TemporaryDirectory() as directory:
            image = Path(directory) / "image"
            image.write_text("#!/bin/sh\nexit 0\n")
            image.chmod(0o755)
            wait4 = os.wait4
            with patch.object(thread_bench.os, "wait4") as wait, \
                 patch.object(thread_bench.time, "monotonic", side_effect=[0.0, 0.05, 0.25, 0.26]), \
                 patch.object(thread_bench.time, "sleep"):
                # The next poll runs after the simulated deadline.
                wait.side_effect = lambda pid, options: (0, 0, None) if wait.call_count == 1 else wait4(pid, 0)
                result = thread_bench.run_once(image, 0.2)
            self.assertTrue(result["timed_out"], result)
            self.assertIsNone(result["exit"])

    def test_phase_comparison_reads_legacy_runs_and_fails_on_incomplete_evidence(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "report.json"
            self.assertEqual(native.phase_comparison(path, ["alloc_4"], 1, 0)[0], "INCOMPLETE")
            candidate = dict(status="COMPLETE", runs=[dict(status="COMPLETE", wall_s=3, timed_out=False)])
            baseline = dict(status="PARTIAL", runs=[dict(status="PARTIAL", wall_s=120.05, timed_out=True)])
            entry = dict(budget_s=120, contenders=dict(candidate=candidate, baseline=baseline))
            def check(code):
                path.write_text(json.dumps(dict(phases=dict(alloc_4=entry))))
                return native.phase_comparison(path, ["alloc_4"], 1, code)
            status, detail, evidence = check(1)
            self.assertEqual((status, evidence["incomplete_phases"]), ("INCOMPLETE", {"candidate": [], "baseline": ["alloc_4"]}))
            self.assertIn("1 censored at 120s", detail)
            baseline["status"] = "COMPLETE"
            self.assertEqual(check(0)[0], "INCOMPLETE")
            entry["contenders"]["baseline"] = candidate
            self.assertEqual(check(0)[0], "COMPLETE")
            self.assertEqual(check(1)[0], "INCOMPLETE")
            del entry["contenders"]["candidate"]
            self.assertEqual(check(0)[0], "INCOMPLETE")

    def test_censored_times_are_observations_only(self):
        def sample(status, wall):
            return dict(status=status, timed_out=status == "PARTIAL", wall_s=wall, user_s=1, system_s=0.1)
        runs = [sample("COMPLETE", 3), sample("PARTIAL", 120.04), sample("FAIL", 1)]
        result = thread_bench.completion_statistics(runs, 120)
        self.assertEqual(result["completed_wall_s"]["values"], [3])
        self.assertEqual(result["wall_s"]["values"], [3, 120.04, 1])
        self.assertEqual((result["timeout_count"], result["failed_count"], result["completed_count"]), (1, 1, 1))
        result = thread_bench.completion_statistics(runs[1:], 120)
        self.assertEqual(result["completed_wall_s"], {})
        self.assertEqual(result["timeout_lower_bound_s"], 120)

    def status(self, code, output):
        class Evidence:
            def check(self, name, status, *args, **kwargs):
                self.status = status
        evidence = Evidence()
        with tempfile.TemporaryDirectory() as directory, \
             patch.object(native, "cli_build", return_value=(True, "", 0)), \
             patch.object(native, "run_sampled", return_value=(code, output, "", 240)):
            native.darwin_thread_bench(evidence, Path("unused"), Path(directory))
        return evidence.status

    def test_complete_successful_benchmark_passes(self):
        self.assertEqual(self.status(0, self.complete), "PASS")

    def test_timed_out_benchmark_cannot_pass(self):
        self.assertEqual(self.status(None, self.complete), "FAIL")

    def test_nonzero_exit_cannot_pass(self):
        self.assertEqual(self.status(1, self.complete), "FAIL")

    def test_missing_phases_cannot_pass(self):
        self.assertEqual(self.status(0, "start_join,1,20000\n"), "FAIL")

    def test_wrong_work_count_cannot_pass(self):
        self.assertEqual(self.status(0, self.complete.replace("mpmc,1,400000", "mpmc,1,1")), "FAIL")

    def test_phase_rejects_duplicate_measurements_and_negative_times(self):
        def verdict(phase, output):
            return thread_bench.judge(phase, dict(exit=0, timed_out=False, stdout=output))[0]

        self.assertEqual(verdict("start_join", "start_join,1,20000\nstart_join,1,20000\n"), "FAIL")
        self.assertEqual(verdict("all", self.complete + "start_join,1,20000\n"), "FAIL")
        self.assertEqual(verdict("all", self.complete.replace("mpmc,1", "mpmc,-1")), "FAIL")
        self.assertEqual(verdict("all", self.complete), "COMPLETE")

    def test_probe_requires_all_workers_and_consistent_totals(self):
        output = ("mpmc_probe,3,4\n" +
                  "".join(f"probe_{role}_{worker},1,0\n" for role in ("producer", "consumer") for worker in range(4)))

        def verdict(stdout):
            return thread_bench.judge("mpmc_probe", dict(exit=0, timed_out=False, stdout=stdout))[0]

        self.assertEqual(verdict(output), "COMPLETE")
        for broken in (output.replace("probe_consumer_1", "unexpected_worker"),
                       output.replace("probe_consumer_1,1", "probe_consumer_1,2"),
                       output.replace("mpmc_probe,3", "mpmc_probe,-1")):
            with self.subTest(broken=broken):
                self.assertEqual(verdict(broken), "FAIL")


class ThreadStartFailureEvidenceTests(unittest.TestCase):
    """Exit status 41 of a Darwin thread sample (run 45078553328) is a failed thread_open_shared; the evidence must say so and a failed sample must never pass."""

    def test_status_table_matches_the_runtime(self):
        source = (HERE.parents[1] / "bunko/kiso/aot/lower/worker_roots.mio").read_text(encoding="utf-8")
        found = re.search(r'kaku names=\[([^\]]*)\];\s*kaku id=12;', source)
        self.assertIsNotNone(found, "wr_call no longer encodes the failed call in the exit status: update thread_bench.decode_runtime_status")
        names = re.findall(r'"([a-z_]+)"', found.group(1))
        self.assertEqual(names, thread_bench.RUNTIME_CALLS[:-1], "the decode table drifted from worker_roots.mio")
        self.assertIn("30+id*4", source.replace(" ", ""), "the exit status formula changed")

    def test_decoding(self):
        decode = thread_bench.decode_runtime_status
        self.assertIn("thread_open_shared returned a value >= 3", decode(41))
        self.assertIn("thread_open_shared returned 1", decode(39))
        self.assertIn("thread_open_shared returned 2", decode(40))
        self.assertIn("gc_block_enter returned 1", decode(31))
        self.assertIn("an unlisted call", decode(30 + 4 * 12 + 3))
        for other in (None, 0, 1, 2, 29, 30, 34, 82, 139, 255):
            self.assertEqual(decode(other), "", other)

    def test_judge_reports_the_decoded_status_and_still_fails(self):
        result = dict(exit=41, timed_out=False, stdout="", stderr="", stderr_full="")
        status, rows, reason = thread_bench.judge("start_join", result)
        self.assertEqual((status, rows), ("FAIL", None))
        self.assertIn("exit 41", reason)
        self.assertIn("thread_open_shared", reason)
        status, rows, reason = thread_bench.judge("start_join", dict(result, exit=3))
        self.assertEqual(status, "FAIL")
        self.assertNotIn("thread runtime call", reason)

    def repeat_status(self, code, runs):
        class Evidence:
            def __init__(self, logs):
                self.logs = logs
            def check(self, name, status, *args, **kwargs):
                self.name, self.status, self.detail, self.required = name, status, args[1] if len(args) > 1 else "", kwargs.get("required", True)
        with tempfile.TemporaryDirectory() as directory:
            evidence = Evidence(Path(directory))
            output = Path(directory) / "thread-start-repeat"
            output.mkdir()
            if runs is not None:
                data = {"phases": {"start_join": {"contenders": {
                    "candidate": {"runs": [dict(status=s, reason=r) for s, r in runs]},
                    "baseline": {"runs": [dict(status="COMPLETE", reason="")] * len(runs)}}}}}
                (output / "report.json").write_text(json.dumps(data))
            with patch.object(native, "run", return_value=(code, "", "", 1.0)):
                native.darwin_thread_start_repeat(evidence, Path("cli"), Path(directory) / "work")
            return evidence

    def test_repeat_check_passes_only_when_every_sample_completed(self):
        good = self.repeat_status(0, [("COMPLETE", "")] * 4)
        self.assertEqual(good.status, "PASS")
        self.assertFalse(good.required, "the evidence check must stay non-required")

    def test_repeat_check_fails_on_one_failed_sample_and_names_it(self):
        bad = self.repeat_status(1, [("COMPLETE", ""), ("FAIL", "exit 41 stderr '' [thread runtime call thread_open_shared returned a value >= 3]"), ("COMPLETE", "")])
        self.assertEqual(bad.status, "FAIL")
        self.assertIn("sample 1", bad.detail)
        self.assertIn("thread_open_shared", bad.detail)
        # a driver that exits 0 cannot launder a failed sample
        laundered = self.repeat_status(0, [("COMPLETE", ""), ("FAIL", "exit 41")])
        self.assertEqual(laundered.status, "FAIL")

    def test_repeat_check_without_report_or_samples_is_not_a_pass(self):
        self.assertEqual(self.repeat_status(0, None).status, "FAIL")
        self.assertEqual(self.repeat_status(0, []).status, "FAIL")

    def burst_status(self, outcomes, build=(0, "", "")):
        """outcomes: one (exit, stdout) per run of the C witness; build: the (exit, out, err) of the compile step."""
        class Evidence:
            def check(self, name, status, *args, **kwargs):
                self.name, self.status, self.detail, self.required = name, status, args[1] if len(args) > 1 else "", kwargs.get("required", True)
        evidence = Evidence()
        queue = list(outcomes)
        def fake(report, label, argv, **kwargs):
            if label.endswith("-build"):
                Path(argv[-1]).write_bytes(b"x")
                return build[0], build[1], build[2], 0.1
            code, out = queue.pop(0)
            return code, out, "", 0.1
        with tempfile.TemporaryDirectory() as directory, patch.object(native, "run", side_effect=fake):
            native.darwin_pthread_burst(evidence, Path(directory), repeat=len(outcomes), threads=100)
        return evidence

    ok_line = "pthread_burst threads=100 created=100 refused=0 first_refused_at=-1 first_errno=0\n"
    refused_line = "pthread_burst threads=100 created=97 refused=3 first_refused_at=41 first_errno=35\n"

    def test_pthread_burst_passes_only_without_any_refusal(self):
        good = self.burst_status([(0, self.ok_line)] * 3)
        self.assertEqual(good.status, "PASS")
        self.assertFalse(good.required)
        bad = self.burst_status([(0, self.ok_line), (1, self.refused_line)])
        self.assertEqual(bad.status, "FAIL")
        import errno
        self.assertIn("errno 35 (%s)" % errno.errorcode[35], bad.detail)   # the name is the host's (EAGAIN on the Darwin runner)
        self.assertIn("without any Mio code", bad.detail)

    def test_pthread_burst_cannot_pass_on_missing_or_contradictory_output(self):
        self.assertEqual(self.burst_status([(0, "")]).status, "FAIL")
        self.assertEqual(self.burst_status([(1, self.ok_line)]).status, "FAIL")   # exit status must agree with the counts
        self.assertEqual(self.burst_status([(0, self.refused_line)]).status, "FAIL")

    def test_pthread_burst_without_a_compiler_is_not_run_never_pass(self):
        self.assertEqual(self.burst_status([], build=(1, "", "clang: not found")).status, "NOT_RUN")

    @unittest.skipUnless(shutil.which("cc"), "needs a C compiler")
    def test_pthread_burst_witness_builds_warning_free_and_counts(self):
        with tempfile.TemporaryDirectory() as directory:
            binary = Path(directory) / "burst"
            built = subprocess.run(["cc", "-O2", "-Wall", "-Wextra", "-Werror", "-std=c11", "-pthread", str(HERE.parents[1] / "tests/threads/pthread_burst.c"), "-o", str(binary)],
                                   capture_output=True, text=True)
            self.assertEqual(built.returncode, 0, built.stderr)
            done = subprocess.run([str(binary), "200"], capture_output=True, text=True)
            self.assertEqual((done.returncode, done.stdout), (0, "pthread_burst threads=200 created=200 refused=0 first_refused_at=-1 first_errno=0\n"))
            self.assertEqual(subprocess.run([str(binary), "0"], capture_output=True, text=True).returncode, 2)


class SeedVerificationTests(unittest.TestCase):
    def setUp(self):
        self.seed_source = load("ci_seed_source", HERE / "seed_source.py")
        self.identity = runner.ACTIVE_SEED

    def test_default_seed_is_native_v21_and_passes(self):
        self.assertEqual(runner.SEED_SHA256, "be555a5e51380a0151c3e4b17d57dd79120123ab170dae3103146d32ab5a0c79")
        default_path = self.seed_source.default_seed_path(self.identity)
        if default_path.is_file():
            info = self.seed_source.verify_seed_file(
                default_path, self.identity, check_arch=True,
                check_signature=(runner.platform.system() == "Darwin"),
            )
            self.assertEqual(info["sha256"], self.identity.sha256)
            self.assertEqual(info["size"], self.identity.size)

    def test_rejects_wrong_tampered_and_wrong_size_seed(self):
        with tempfile.TemporaryDirectory() as directory:
            bad = Path(directory) / "bad-seed"
            bad.write_bytes(b"not-a-valid-seed")
            with self.assertRaisesRegex(ValueError, "size mismatch"):
                self.seed_source.verify_seed_file(bad, self.identity, check_arch=False, check_signature=False)
            tampered = Path(directory) / "tampered-seed"
            tampered.write_bytes(b"\x00" * self.identity.size)
            with self.assertRaisesRegex(ValueError, "SHA-256 mismatch"):
                self.seed_source.verify_seed_file(tampered, self.identity, check_arch=False, check_signature=False)

    def test_rejects_wrong_macho_architecture(self):
        import struct
        with tempfile.TemporaryDirectory() as directory:
            x86_64 = Path(directory) / "x86_64-macho"
            x86_64.write_bytes(struct.pack("<IIII", 0xFEEDFACF, 0x01000007, 3, 2) + b"\x00" * 64)
            with self.assertRaisesRegex(ValueError, "darwin-arm64 Mach-O"):
                self.seed_source.verify_macho_arm64(x86_64)

    def test_rejects_wrong_release_and_asset_identity(self):
        release = dict(
            id=self.identity.release_id, tag_name=self.identity.tag, immutable=True, draft=False,
            assets=[dict(id=self.identity.asset_id, name=self.identity.asset_name, state="uploaded",
                         size=self.identity.size, url=f"{self.seed_source.API}/assets/{self.identity.asset_id}",
                         browser_download_url=f"https://github.com/mio-kobo/mio/releases/download/{self.identity.tag}/{self.identity.asset_name}",
                         digest="sha256:" + self.identity.sha256)],
        )
        with tempfile.TemporaryDirectory() as directory:
            dest = Path(directory) / self.identity.asset_name
            bad_release = dict(release, id=999999)
            with patch.object(self.seed_source, "request", return_value=io.BytesIO(json.dumps(bad_release).encode())):
                with self.assertRaisesRegex(ValueError, "release identity"):
                    self.seed_source.download_seed(self.identity, dest)
            bad_asset = dict(release, assets=[dict(release["assets"][0], id=888888)])
            with patch.object(self.seed_source, "request", return_value=io.BytesIO(json.dumps(bad_asset).encode())):
                with self.assertRaises(self.seed_source.SeedUnavailable):
                    self.seed_source.download_seed(self.identity, dest)

    def test_missing_seed_returns_not_run(self):
        with tempfile.TemporaryDirectory() as directory:
            missing = Path(directory) / "missing-seed"
            self.assertEqual(self.seed_source.main(["--check", "--path", str(missing)]), 2)


class CrossStageAAndRuntimeABITests(unittest.TestCase):
    def test_cross_targets_include_secondary_platforms_and_workflows_wire_stage_a(self):
        native_platforms = load("ci_native_platforms", HERE / "native_platforms.py")
        self.assertEqual(
            native_platforms.CROSS_TARGETS,
            ("darwin-arm64", "windows-amd64", "darwin-amd64", "linux-arm64", "windows-arm64"),
        )
        root = HERE.parents[1]
        platforms_yml = (root / ".github/workflows/native-platforms.yml").read_text(encoding="utf-8")
        for key in ("darwin_amd64", "linux_arm64", "windows_arm64"):
            self.assertIn(f"{key}: ${{{{ steps.native.outputs.{key} }}}}", platforms_yml)
            self.assertIn(f"stage_a_sha: ${{{{ needs.bootstrap.outputs.{key} }}}}", platforms_yml)
        for wf in ("native-arm64.yml", "native-darwin-amd64.yml", "native-windows-arm64.yml"):
            text = (root / ".github/workflows" / wf).read_text(encoding="utf-8")
            self.assertIn("stage_a_artifact:", text)
            self.assertIn("if: inputs.stage_a_artifact != ''", text)
            self.assertIn("--stage-a build/stage-a/", text)
        ci_full = (root / ".github/workflows/ci-full.yml").read_text(encoding="utf-8")
        self.assertIn("go-bootstrap-reference full", ci_full)

    def test_start_from_stage_a_and_cross_equals_native(self):
        native_platforms = load("ci_native_platforms", HERE / "native_platforms.py")
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            seeds = root / "stage-a"
            seeds.mkdir()
            stage_a = seeds / "mio-linux-arm64"
            stage_a.write_bytes(b"stage-a-binary")
            digest = native_platforms.sha256(stage_a)
            (seeds / "manifest.json").write_text(json.dumps({"linux-arm64": {"sha256": digest}}))
            out = root / "out"
            report = native_platforms.Report("linux-arm64", out)
            work = out / "work"
            work.mkdir()
            fake_cli = work / "mio-B"
            with patch.object(native_platforms, "smoke"), \
                 patch.object(native_platforms, "cli_chain", return_value=fake_cli):
                report.hashes["cli-B"] = digest
                cli, done = native_platforms.start_from_stage_a(report, "linux-arm64", work, str(stage_a), digest, False)
                self.assertIsNone(done)
                self.assertEqual(cli, fake_cli)
                native_platforms.check_cross_equals_native(report)
            self.assertEqual([c["status"] for c in report.checks if c["name"] in ("stage-a-sha256", "cross-equals-native")],
                             ["PASS", "PASS"])

            bad_report = native_platforms.Report("linux-arm64", root / "bad-out")
            (root / "bad-out/work").mkdir(parents=True)
            cli, done = native_platforms.start_from_stage_a(bad_report, "linux-arm64", root / "bad-out/work", str(stage_a), "0" * 64, False)
            self.assertIsNone(cli)
            self.assertEqual(done, 1)

    def test_runtime_abi_resolve_jobs_and_deterministic_parallel_order(self):
        abi = load("runtime_abi_run", HERE.parents[1] / "tests/runtime-abi/run.py")
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("MIO_RUNTIME_ABI_JOBS", None)
            with patch.object(abi.os, "cpu_count", return_value=8):
                self.assertEqual(abi.resolve_jobs(), 3)
            with patch.object(abi.os, "cpu_count", return_value=2):
                self.assertEqual(abi.resolve_jobs(), 2)
        with patch.dict(os.environ, {"MIO_RUNTIME_ABI_JOBS": "1"}):
            self.assertEqual(abi.resolve_jobs(), 1)
        with patch.dict(os.environ, {"MIO_RUNTIME_ABI_JOBS": "4"}):
            self.assertEqual(abi.resolve_jobs(), 4)
        for bad in ("0", "-1", "abc"):
            with patch.dict(os.environ, {"MIO_RUNTIME_ABI_JOBS": bad}):
                with self.assertRaises(SystemExit):
                    abi.resolve_jobs()

        # Verify parallel execution preserves deterministic case ordering and isolates cwd per case
        with tempfile.TemporaryDirectory() as directory:
            tmp = Path(directory)
            fake_mio = tmp / "mio"
            fake_mio.write_text("#!/bin/sh\nexit 0\n")
            fake_mio.chmod(0o755)
            out1 = tmp / "out-serial"
            out2 = tmp / "out-parallel"

            def fake_run(argv, timeout, cwd=None, env=None):
                if len(argv) >= 2 and str(argv[1]) == "build":
                    out_flag = argv.index("-o")
                    target_path = Path(argv[out_flag + 1])
                    target_path.write_text("#!/bin/sh\nexit 0\n")
                    return 0, b"built\n", b"", 0.01, False
                case_name = Path(argv[0]).name.rsplit("-", 1)[0]
                expected = (HERE.parents[1] / "tests/runtime-abi/cases" / f"{case_name}.expected").read_bytes()
                return 0, expected, b"", 0.01, False

            cases = sorted(p.stem for p in (HERE.parents[1] / "tests/runtime-abi/cases").glob("*.mio"))[:4]
            for jobs, out_dir in (("1", out1), ("2", out2)):
                with patch.dict(os.environ, {"MIO_RUNTIME_ABI_JOBS": jobs}), \
                     patch.object(abi, "host_target", return_value="linux-amd64"), \
                     patch.object(abi, "run", side_effect=fake_run), \
                     patch.object(sys, "argv", ["run.py", "--mio", str(fake_mio), "--target", "linux-amd64",
                                                "--suite", "contract", "--modes", "normal",
                                                "--cases", ",".join(cases), "--output", str(out_dir)]):
                    # Force serial or thread/process-safe execution in unit test with patched run
                    with patch.object(abi.concurrent.futures, "ProcessPoolExecutor", abi.concurrent.futures.ThreadPoolExecutor):
                        rc = abi.main()
                    self.assertEqual(rc, 0)
            r1 = json.loads((out1 / "results.json").read_text())
            r2 = json.loads((out2 / "results.json").read_text())
            self.assertEqual([item["case"] for item in r1["results"]], cases)
            self.assertEqual([item["case"] for item in r2["results"]], cases)
            self.assertEqual(r1["summary"], {"PASS": len(cases)})
            self.assertEqual(r2["summary"], {"PASS": len(cases)})


if __name__ == "__main__":
    unittest.main(verbosity=2)
