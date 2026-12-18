from argparse import Namespace
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import stat
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import native_platforms


class DarwinQuickEvidenceTests(unittest.TestCase):
    def setUp(self):
        work = TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.root = Path(work.name)

    def test_local_darwin_cli_stress_is_opt_in(self):
        command = ["native_platforms.py", "darwin", "--stage-a", "mio-darwin-arm64",
                   "--expect-sha256", "a" * 64, "--output", str(self.root)]
        for opts, expected in (([], False), (["--run-thread-stress"], True)):
            with (patch.object(sys, "argv", command + opts),
                  patch.object(native_platforms, "follower") as follower):
                native_platforms.main()
            self.assertEqual(follower.call_args.args[1], "darwin-arm64")
            self.assertIs(follower.call_args.args[0].run_thread_stress, expected)

    def test_skipped_stress_is_optional_and_passes_full_summary(self):
        report = native_platforms.Report("darwin-arm64", self.root / "native")
        report.data["profile"] = "full"
        report.check("cli-fixed-point", "PASS", "native")
        native_platforms.skipped_darwin_thread_stress(report)
        checks = report.checks[1:]
        self.assertEqual({item["name"] for item in checks}, {
            "observed-cli-build", "observed-self-build",
            "darwin-worker-baseline", "darwin-thread-probe", "darwin-thread-epochs",
            "darwin-thread-lockstress", "darwin-thread-alloc-wait", "darwin-thread-repro",
            "darwin-thread-bench",
            "darwin-thread-phases-baseline", "darwin-thread-phases", "darwin-thread-start-repeat",
            "darwin-pthread-burst", "darwin-thread-observe",
        })
        self.assertTrue(all(item["status"] == "NOT_RUN" and not item["required"] and
                            "--run-thread-stress" in item["reason"] for item in checks))
        args = Namespace(reports=report.output, output=self.root / "summary", targets="darwin-arm64",
                         expect_profile=["darwin-arm64=full"], run_examples=False)
        self.assertEqual(native_platforms.summary(args), 0)

    def test_package_evidence_preserves_bootstrap_failure_and_provenance(self):
        report = native_platforms.Report("darwin-arm64", self.root / "native")
        report.data["profile"] = "full"
        report.data["distribution_input"] = {"version": "2.2.0-pr.test"}
        report.hashes.update({"cli-B": "full", "core-cli-B": "core"})
        report.check("cli-fixed-point", "PASS", "native")
        report.check("core-cli-fixed-point", "FAIL", "native", "Core images differ")
        output = self.root / "package"
        native_platforms.save_package_report(report, output)
        report.check("darwin-dylib", "PASS", "native")
        data = json.loads((output / "report.json").read_text())
        self.assertEqual(data["profile"], "package")
        for key in ("source_sha", "distribution_input", "run", "hashes"):
            self.assertEqual(data[key], report.data[key])
        self.assertEqual(data["checks"][:2], report.checks[:2])
        self.assertEqual(data["failed_required"], ["core-cli-fixed-point"])
        self.assertEqual(report.data["profile"], "full")

    def test_original_cross_check_requires_matching_manifest_and_native_image(self):
        original = self.root / "original"
        prepared = original / "build/distribution-source"
        # 在原始源码树中创建 RESOURCE_DATA 占位文件，覆盖直连路径
        resource_data = original / native_platforms.RESOURCE_DATA
        resource_data.parent.mkdir(parents=True, exist_ok=True)
        resource_data.write_text("// stub resource data\n", encoding="utf-8")
        work = self.root / "work"
        work.mkdir()
        stage = self.root / "mio-darwin-arm64"
        stage.write_bytes(b"original")
        digest = native_platforms.sha256(stage)
        (self.root / "manifest.json").write_text(json.dumps({"darwin-arm64": {"sha256": digest}}))

        def build(report, label, compiler, entry, target, output, *, cwd, env):
            self.assertEqual(compiler.read_bytes(), b"original")
            self.assertEqual((cwd, env["MIO_BUNKO"]), (original, original / "bunko"))
            output.write_bytes(native_image)
            return True, "", 1

        for expected, native_image, failed in (
            (digest, b"original", []),
            (digest, b"different", ["original-cross-equals-native"]),
            ("0" * 64, b"original", ["original-stage-a-sha256"]),
        ):
            with self.subTest(expected=expected, native_image=native_image):
                report = native_platforms.Report("darwin-arm64", self.root / "report")
                report.data["distribution_input"] = {"version": "2.2.0-pr.test"}
                with (patch.object(native_platforms, "ROOT", prepared),
                      patch.object(native_platforms, "resolve_git_root", return_value=original),
                      patch.object(native_platforms, "cli_build", side_effect=build) as compiler):
                    native_platforms.check_original_cross_build(report, "darwin-arm64", work, stage, expected)
                self.assertEqual(compiler.call_count, int(expected == digest))
                self.assertEqual(report.data["failed_required"], failed)

    def test_original_cross_check_generates_fallback_source_when_resource_data_missing(self):
        # 当原始源码树缺少 RESOURCE_DATA 时，验证回退复制 selfhost/bunko 并调用 embed_bunko 的路径
        original = self.root / "original"
        prepared = original / "build/distribution-source"
        (original / "selfhost" / "cli").mkdir(parents=True)
        (original / "selfhost" / "cli" / "main.mio").write_text('chant("ok");\n', encoding="utf-8")
        (original / "bunko" / "kiso").mkdir(parents=True)
        (original / "bunko" / "kiso" / "mod.mio").write_text("// kiso\n", encoding="utf-8")
        work = self.root / "work"
        work.mkdir()
        stage = self.root / "mio-darwin-arm64"
        stage.write_bytes(b"original")
        digest = native_platforms.sha256(stage)
        (self.root / "manifest.json").write_text(json.dumps({"darwin-arm64": {"sha256": digest}}))
        fallback_source = work / "original-full-source"

        def build(report, label, compiler, entry, target, output, *, cwd, env):
            self.assertEqual(compiler.read_bytes(), b"original")
            self.assertEqual((cwd, env["MIO_BUNKO"]), (fallback_source, fallback_source / "bunko"))
            self.assertTrue((fallback_source / "selfhost" / "cli" / "main.mio").is_file())
            self.assertTrue((fallback_source / "bunko" / "kiso" / "mod.mio").is_file())
            output.write_bytes(b"original")
            return True, "", 1

        report = native_platforms.Report("darwin-arm64", self.root / "report-fallback")
        report.data["distribution_input"] = {"version": "2.2.0-pr.test"}
        with (patch.object(native_platforms, "ROOT", prepared),
              patch.object(native_platforms, "resolve_git_root", return_value=original),
              patch.object(native_platforms, "embed_bunko") as embed_mock,
              patch.object(native_platforms, "cli_build", side_effect=build) as compiler):
            native_platforms.check_original_cross_build(report, "darwin-arm64", work, stage, digest)
        embed_mock.assert_called_once_with(fallback_source)
        self.assertEqual(compiler.call_count, 1)
        self.assertEqual(report.data["failed_required"], [])

    def test_report_concurrent_checks_write_complete_json(self):
        report = native_platforms.Report("darwin-arm64", self.root / "concurrent")

        def worker(i):
            report.check("n%d" % i, "PASS", "native", required=False)

        with ThreadPoolExecutor(max_workers=native_platforms.CI_INNER_WORKERS) as pool:
            list(pool.map(worker, range(40)))
        data = json.loads((report.output / "report.json").read_text())
        self.assertEqual(len(data["checks"]), 40)
        self.assertEqual({item["name"] for item in data["checks"]}, {"n%d" % i for i in range(40)})
        self.assertEqual(data["status"], "PASS")
        self.assertEqual(native_platforms.CI_INNER_WORKERS, 3)

    def test_flight_recorder_suites_cover_pr_required_set(self):
        self.assertEqual(len(native_platforms.DARWIN_FLIGHT_RECORDER_SUITES), 23)
        self.assertEqual(native_platforms.DARWIN_FLIGHT_RECORDER_SUITES[-1], "")

    def test_darwin_thread_programs_compiles_thirty_eight_images(self):
        report = native_platforms.Report("darwin-arm64", self.root / "programs")
        work = self.root / "thread-programs"
        builds = []

        def fake_build(rep, label, cli, entry, target, output, extra=(), **kwargs):
            Path(output).parent.mkdir(parents=True, exist_ok=True)
            Path(output).write_bytes(b"ok")
            builds.append(label)
            return True, "", 0

        with (patch.object(native_platforms, "cli_build", side_effect=fake_build),
              patch.object(native_platforms, "run_sampled", return_value=(0, "", "", 0.1))):
            native_platforms.darwin_thread_programs(report, "mio", work)
        self.assertEqual(len(builds), 38)
        self.assertEqual(len(set(builds)), 38)


def make_repo(root: Path, include_kiso: bool = True) -> tuple[Path, str]:
    repo = root / "repo"
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.invalid"], cwd=repo, check=True)
    (repo / "selfhost" / "cli").mkdir(parents=True)
    (repo / "selfhost" / "cli" / "main.mio").write_text('chant("ok");\n', encoding="utf-8")
    if include_kiso:
        (repo / "bunko" / "kiso").mkdir(parents=True)
        (repo / "bunko" / "kiso" / "mod.mio").write_text("// kiso\n", encoding="utf-8")
    else:
        (repo / "README.md").write_text("no bunko\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True, capture_output=True)
    sha = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo, check=True, capture_output=True, text=True).stdout.strip()
    subprocess.run(["git", "remote", "add", "origin", str(repo)], cwd=repo, check=True)
    return repo, sha


def make_fake_cli(path: Path, exit_code: int = 0) -> Path:
    py = sys.executable
    path.write_text(
        f"#!{py}\nimport sys\nfrom pathlib import Path\n"
        f"if {exit_code} != 0:\n    sys.exit({exit_code})\n"
        "out = Path(sys.argv[sys.argv.index('-o') + 1])\n"
        "out.write_bytes(b'baseline-binary')\n",
        encoding="utf-8",
    )
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


class DarwinBaselineProvenanceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def test_valid_historical_baseline_from_disposable_cwd(self):
        repo, sha = make_repo(self.root, include_kiso=True)
        disposable_cwd = self.root / "disposable"
        disposable_cwd.mkdir()
        cli = make_fake_cli(self.root / "mio-cli", exit_code=0)
        report = native_platforms.Report("darwin-arm64", self.root / "out")
        work = self.root / "work"
        work.mkdir()
        old_cwd = Path.cwd()
        try:
            import os
            os.chdir(disposable_cwd)
            res = native_platforms.prepare_darwin_baseline(report, cli, work, baseline_sha=sha, repo_root=repo)
        finally:
            os.chdir(old_cwd)
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["status"], "PASS")
        self.assertEqual(res["baseline_sha"], sha)
        self.assertTrue(res["archive_sha256"])
        self.assertTrue(res["cli_sha256"])

    def test_invalid_baseline_sha_fails_explicitly(self):
        repo, _ = make_repo(self.root, include_kiso=True)
        cli = make_fake_cli(self.root / "mio-cli")
        report = native_platforms.Report("darwin-arm64", self.root / "out")
        work = self.root / "work"
        work.mkdir()
        res = native_platforms.prepare_darwin_baseline(report, cli, work, baseline_sha="0" * 40, repo_root=repo)
        self.assertFalse(res["ok"])
        self.assertEqual(res["status"], "BASELINE_NOT_AVAILABLE")

    def test_missing_bunko_kiso_is_rejected(self):
        repo, sha = make_repo(self.root, include_kiso=False)
        cli = make_fake_cli(self.root / "mio-cli")
        report = native_platforms.Report("darwin-arm64", self.root / "out")
        work = self.root / "work"
        work.mkdir()
        res = native_platforms.prepare_darwin_baseline(report, cli, work, baseline_sha=sha, repo_root=repo)
        self.assertFalse(res["ok"])
        self.assertIn("bunko/kiso", res["reason"])

    def test_corrupt_source_archive_is_rejected(self):
        repo, sha = make_repo(self.root, include_kiso=True)
        cli = make_fake_cli(self.root / "mio-cli")
        report = native_platforms.Report("darwin-arm64", self.root / "out")
        work = self.root / "work"
        work.mkdir()
        orig_run = native_platforms.run

        def corrupt_archive(rep, label, argv, **kwargs):
            r = orig_run(rep, label, argv, **kwargs)
            if label == "darwin-thread-phases-baseline-archive":
                (work / "baseline-src.tar").write_bytes(b"not-a-tar-archive")
            return r

        with patch.object(native_platforms, "run", side_effect=corrupt_archive):
            res = native_platforms.prepare_darwin_baseline(report, cli, work, baseline_sha=sha, repo_root=repo)
        self.assertFalse(res["ok"])
        self.assertIn("corrupt", res["reason"])

    def test_missing_compiler_executable_is_rejected(self):
        repo, sha = make_repo(self.root, include_kiso=True)
        report = native_platforms.Report("darwin-arm64", self.root / "out")
        work = self.root / "work"
        work.mkdir()
        res = native_platforms.prepare_darwin_baseline(report, self.root / "nonexistent-cli", work, baseline_sha=sha, repo_root=repo)
        self.assertFalse(res["ok"])
        self.assertIn("missing compiler", res["reason"])

    def test_baseline_compilation_failure_records_baseline_not_available(self):
        repo, sha = make_repo(self.root, include_kiso=True)
        cli = make_fake_cli(self.root / "mio-cli", exit_code=2)
        report = native_platforms.Report("darwin-arm64", self.root / "out")
        work = self.root / "work"
        work.mkdir()
        res = native_platforms.prepare_darwin_baseline(report, cli, work, baseline_sha=sha, repo_root=repo)
        self.assertFalse(res["ok"])
        self.assertEqual(res["status"], "BASELINE_NOT_AVAILABLE")
        self.assertIn("compilation failed", res["reason"])


if __name__ == "__main__":
    unittest.main()
