"""Validate the release workflows as YAML and enforce the version-independent design.

These tests parse the real workflow files; they do not execute GitHub Actions.
The distribution and package-manager release workflows additionally run these
checks in CI before any native artifact is accepted.
"""
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
import sys
import os
import subprocess

import yaml

from select_artifacts import select_artifacts

ROOT = Path(__file__).resolve().parents[2]
WORKFLOWS = ROOT / '.github/workflows'
RELEASE_WORKFLOWS = (
    'distribution-pr.yml',
    'package-managers.yml',
    'release-candidate.yml',
    'ci-pr.yml',
    'native.yml',
    'web.yml',
)


def load(name):
    return yaml.safe_load((WORKFLOWS / name).read_text(encoding='utf-8'))


def triggers(document):
    value = document.get('on', document.get(True))
    if value is None:
        raise AssertionError('workflow has no on: trigger')
    return value


class WorkflowYamlTests(unittest.TestCase):
    def test_distribution_native_summary_receives_all_native_job_results(self):
        summary = load('distribution-candidates.yml')['jobs']['summary']
        step = next(step for step in summary['steps'] if 'native_platforms.py summary' in step.get('run', ''))
        self.assertEqual(step.get('env'), {
            'NATIVE_LINUX_JOB_RESULT': '${{ needs.linux.result }}',
            'NATIVE_DARWIN_ARM64_JOB_RESULT': '${{ needs.follower-darwin-arm64.result }}',
            'NATIVE_WINDOWS_AMD64_JOB_RESULT': '${{ needs.follower-windows-amd64.result }}',
            'DISTRIBUTION_KIND': '${{ needs.scope.outputs.kind }}',
            'SPLIT_APPLE': '${{ inputs.split_apple || false }}',
            'QUALIFY_LINUX_ARM64': '${{ needs.qualify-linux-arm64.result }}',
            'QUALIFY_DARWIN_AMD64': '${{ needs.qualify-darwin-amd64.result }}',
            'QUALIFY_WINDOWS_ARM64': '${{ needs.qualify-windows-arm64.result }}',
        })

    def test_secondary_chains_have_scoped_full_and_release_routes(self):
        native = load('native-platforms.yml')['jobs']
        full = load('ci-full.yml')
        release = load('distribution-candidates.yml')['jobs']
        self.assertIn('schedule', triggers(full))
        self.assertNotIn('pull_request', triggers(full))
        self.assertEqual(triggers(full)['schedule'], [{'cron': '19 19 * * 0'}])
        self.assertEqual(full['jobs']['native']['if'], "github.event_name != 'merge_group'")
        self.assertEqual(triggers(load('native.yml'))['workflow_dispatch']['inputs']['comprehensive']['type'], 'boolean')
        self.assertTrue(full['jobs']['native']['with']['comprehensive'])
        self.assertEqual(native['linux']['needs'], ['scope', 'bootstrap'])
        self.assertEqual(native['follower']['needs'], ['scope', 'bootstrap'])
        for target in ('linux-arm64', 'darwin-amd64', 'windows-arm64'):
            with self.subTest(target=target):
                secondary = native[target]
                qualifier = release['qualify-' + target]
                self.assertEqual(secondary['uses'], qualifier['uses'])
                self.assertNotIn('smoke', secondary['with'])
                self.assertIn(target, secondary['if'])
                self.assertNotIn('smoke', qualifier['with'])
                self.assertTrue(qualifier['with']['run_examples'])
                self.assertIn('qualify-' + target, release['summary']['needs'])
        self.assertIn('summary', release['required']['needs'])

    def test_only_distribution_qualifiers_append_the_report_attempt(self):
        native = load('native-platforms.yml')['jobs']
        release = load('distribution-candidates.yml')['jobs']
        suffix = "${{ inputs.report_with_attempt && format('-{0}', github.run_attempt) || '' }}"
        for target in ('linux-arm64', 'darwin-amd64', 'windows-arm64'):
            with self.subTest(target=target):
                qualifier = release['qualify-' + target]
                self.assertIs(qualifier['with'].get('report_with_attempt'), True)
                self.assertNotIn('report_with_attempt', native[target]['with'])
                workflow = load(Path(qualifier['uses']).name)
                option = triggers(workflow)['workflow_call']['inputs']['report_with_attempt']
                self.assertEqual(option['type'], 'boolean')
                self.assertIs(option['default'], False)
                names = [step['with']['name'] for job in workflow['jobs'].values()
                         for step in job['steps'] if step.get('uses', '').startswith('actions/upload-artifact@')
                         and step['with']['name'].startswith('native-report-')]
                self.assertEqual(names, ['native-report-' + target + '-${{ github.run_id }}' + suffix])

    def test_every_workflow_is_valid_yaml_with_triggers_and_jobs(self):
        paths = sorted(WORKFLOWS.glob('*.yml'))
        self.assertTrue(paths)
        for path in paths:
            with self.subTest(workflow=path.name):
                document = yaml.safe_load(path.read_text(encoding='utf-8'))
                self.assertIsInstance(document, dict)
                # PyYAML implements YAML 1.1, where the bare ``on`` key parses as True.
                self.assertTrue('on' in document or True in document,
                                'the YAML 1.1 on key may be parsed as True')
                self.assertIsInstance(triggers(document), (dict, str, list))
                self.assertIsInstance(document.get('jobs'), dict)
                self.assertTrue(document['jobs'])

    def test_modified_release_workflows_parse(self):
        for name in RELEASE_WORKFLOWS:
            with self.subTest(workflow=name):
                document = load(name)
                self.assertIsInstance(document['jobs'], dict)

    def test_no_workflow_uses_pull_request_target(self):
        for path in sorted(WORKFLOWS.glob('*.yml')):
            with self.subTest(workflow=path.name):
                self.assertNotIn('pull_request_target', path.read_text(encoding='utf-8'))


class MacOSQuotaTests(unittest.TestCase):
    def test_consolidated_pr_macos_routes_and_runner_count(self):
        sys.path.insert(0, str(ROOT / 'scripts/ci'))
        try:
            from path_scope import route
        finally:
            sys.path.pop(0)

        quick = load('ci-pr.yml')['jobs']
        apple = quick['apple']
        self.assertEqual(apple['runs-on'], 'macos-15')
        self.assertEqual(apple['env']['MIO_CI_JOBS'], '3')
        self.assertEqual(apple['needs'], ['infrastructure', 'reference', 'native-platforms', 'distribution'])
        self.assertIn("needs.reference.result == 'success'", apple['if'])
        self.assertIn("needs.reference.result == 'skipped'", apple['if'])
        self.assertEqual({step['id'] for step in apple['steps'] if 'id' in step},
                         {'quality', 'supplementary', 'seed-native', 'fixtures', 'platform-native', 'packaging'})
        self.assertEqual(quick['gate']['name'], 'Mio CI / required')
        self.assertEqual(load('web.yml')['jobs']['gate']['name'], 'Web / linux-amd64 + Chromium')

        for workflow in ('ci-full.yml', 'native.yml', 'distribution-pr.yml', 'native-ffi-fixtures.yml'):
            self.assertNotIn('pull_request', triggers(load(workflow)))
            self.assertIn('merge_group', triggers(load(workflow)))
        for name in ('ci-pr.yml', 'web.yml', 'setup-mio-action.yml'):
            self.assertIn('pull_request', triggers(load(name)))
            self.assertIn('cancel-in-progress', load(name)['concurrency'])
        setup = load('setup-mio-action.yml')['jobs']['setup']['strategy']['matrix']['os']
        self.assertIn("""github.event_name == 'pull_request' && '["ubuntu-24.04","windows-2025"]'""", setup)

        native = load('native-platforms.yml')['jobs']
        distro = load('distribution-candidates.yml')['jobs']
        self.assertTrue(quick['native-platforms']['with']['split_apple'])
        self.assertTrue(quick['distribution']['with']['split_apple'])
        self.assertIn('windows_followers', native['follower']['strategy']['matrix'])
        for job in ('candidate-darwin', 'follower-darwin-arm64'):
            self.assertIn('!inputs.split_apple', distro[job]['if'])
        self.assertIn("github.event_name == 'workflow_dispatch'", distro['trusted-seed']['if'])
        for name in ('ci-pr.yml', 'native-platforms.yml', 'distribution-candidates.yml'):
            for job in load(name)['jobs'].values():
                self.assertNotIn('write', job.get('permissions', {}).values())
        intel = load('native-darwin-amd64.yml')['jobs']
        self.assertEqual([job['runs-on'] for job in intel.values()], ['macos-15-intel'])

        cases = (
            ('docs/testing.md', [], (0, 0)),
            ('selfhost/pipeline/dylib.mio', ['darwin-arm64'], (1, 0)),
            ('selfhost/pipeline/shared_linux.mio', ['linux-amd64'], (0, 0)),
            ('bunko/kiso/aot/lowerwin/lowerwin.mio', ['windows-amd64'], (0, 0)),
            ('bunko/kiso/aot/lowerlinux/darwinabi.mio', ['darwin-amd64'], (0, 1)),
            ('selfhost/cli/main.mio', ['darwin-arm64', 'linux-amd64'], (1, 0)),
        )
        for path, expected_targets, expected_runners in cases:
            with self.subTest(path=path):
                self.assertTrue((ROOT / path).is_file())
                plan = route([path])
                self.assertEqual(plan['targets'], expected_targets)
                runners = (int('darwin-arm64' in plan['targets']), int('darwin-amd64' in plan['targets']))
                self.assertEqual(runners, expected_runners)
                self.assertLessEqual(sum(runners), 1)

    def test_darwin_stress_is_enabled_only_by_the_weekly_full_workflow(self):
        full = load('ci-full.yml')
        self.assertEqual(triggers(full)['schedule'], [{'cron': '19 19 * * 0'}])
        self.assertIs(full['jobs']['native']['with']['comprehensive'], True)
        self.assertEqual(full['jobs']['native']['with']['run_thread_stress'],
                         "${{ github.event_name == 'schedule' || inputs.run_thread_stress == true }}")
        native = load('native.yml')
        self.assertNotIn('run_thread_stress', triggers(native)['workflow_dispatch']['inputs'])
        self.assertIs(triggers(native)['workflow_call']['inputs']['run_thread_stress']['default'], False)
        self.assertEqual(native['jobs']['platforms']['with']['run_thread_stress'],
                         "${{ inputs.run_thread_stress || false }}")
        platforms = load('native-platforms.yml')
        self.assertIs(triggers(platforms)['workflow_call']['inputs']['run_thread_stress']['default'], False)
        follower = platforms['jobs']['follower']['steps']
        declaration = next(step['run'] for step in follower if '--run-thread-stress' in step.get('run', ''))
        self.assertIn("${{ inputs.run_thread_stress && matrix.command == 'darwin' && '--run-thread-stress' || '' }}",
                      declaration)

    def test_darwin_candidates_reuse_the_full_bootstrap_only_when_both_are_in_scope(self):
        steps = load('ci-pr.yml')['jobs']['apple']['steps']
        native = next(step for step in steps if step.get('id') == 'platform-native')
        packaging = next(step for step in steps if step.get('id') == 'packaging')
        prepare = next(step for step in steps if '--disposable-checkout build/distribution-source' in step.get('run', ''))
        self.assertLess(steps.index(prepare), steps.index(native))
        self.assertEqual(prepare['if'], packaging['if'])
        cases = ((True, True), (True, False), (False, True))
        for run_native, run_package in cases:
            with self.subTest(run_native=run_native, run_package=run_package):
                env = dict(os.environ, RUN_DARWIN_NATIVE=str(run_native).lower(),
                           RUN_DARWIN_PACKAGING=str(run_package).lower(), GITHUB_RUN_ATTEMPT='1')
                stub = 'python() { printf "%s\\n" "$*"; }\n'
                calls = []
                for enabled, step, sha in ((run_native, native, 'original'), (run_package, packaging, 'candidate')):
                    if enabled:
                        result = subprocess.run(['bash', '-e', '-c', stub + step['run']],
                                                env=dict(env, EXPECTED_SHA256=sha, PACKAGE_SHA256='candidate'),
                                                capture_output=True, text=True, check=True)
                        calls.extend(result.stdout.splitlines())
                bootstraps = [call for call in calls if 'native_platforms.py darwin ' in call]
                self.assertEqual(len(bootstraps), 1)
                bootstrap = bootstraps[0]
                self.assertEqual('--profile package' in bootstrap, not run_native)
                self.assertNotIn('--run-thread-stress', bootstrap)
                self.assertEqual('--expect-sha256 candidate' in bootstrap, run_package)
                self.assertEqual('--original-sha256 original' in bootstrap, run_native and run_package)
                self.assertEqual('--package-report build/apple-package-native' in bootstrap,
                                 run_native and run_package)
                if run_package:
                    work = 'build/native/darwin-arm64/work' if run_native else 'build/apple-package-native/work'
                    self.assertTrue(any(f'--compiler {work}/mio-B --core-compiler {work}/mio-core-B' in c for c in calls))
                    self.assertTrue(any('--expect-profile darwin-arm64=package' in c for c in calls))
                    self.assertTrue(any('scripts/distribution/verify.py' in c for c in calls))
                    self.assertTrue(any('scripts/package_managers/test_install.py' in c for c in calls))
                if run_native:
                    self.assertTrue(any('--expect-profile darwin-arm64=full --run-examples' in c for c in calls))

    def test_pr_gates_accept_scoped_success_and_reject_missing_apple_evidence(self):
        jobs = load('ci-pr.yml')['jobs']
        cases = (
            ('docs', '[]', 'skipped', 'false', 'true'),
            ('Linux', '["linux-amd64"]', 'success', 'false', 'false'),
            ('Darwin', '["darwin-arm64"]', 'success', 'true', 'false'),
            ('core', '["darwin-arm64","linux-amd64"]', 'success', 'true', 'false'),
        )
        with TemporaryDirectory() as work:
            for name, targets, platforms, darwin, docs in cases:
                with self.subTest(name=name):
                    def run(job, **values):
                        env = dict(os.environ, GITHUB_STEP_SUMMARY=str(Path(work) / 'summary'),
                                   GITHUB_BASE_REF='Mio-2.2.0', PLAN='success', DOCS_ONLY=docs, **values)
                        return subprocess.run(['bash', '-c', jobs[job]['steps'][0]['run']],
                                              env=env, capture_output=True, text=True)
                    result = 'success' if darwin == 'true' else 'skipped'
                    args = dict(TARGETS=targets, PLATFORMS_RESULT=platforms, DARWIN_REQUIRED=darwin)
                    self.assertEqual(run('native-gate', DARWIN_RESULT=result, **args).returncode, 0)
                    self.assertEqual(run('ffi-gate', EXPECTED=darwin, FIXTURE_RESULT=result).returncode, 0)
                    self.assertEqual(run('distribution-gate', EXPECTED='false', DIST_RESULT='skipped').returncode, 0)
                    if darwin == 'true':
                        self.assertNotEqual(run('native-gate', DARWIN_RESULT='skipped', **args).returncode, 0)
                        self.assertNotEqual(run('ffi-gate', EXPECTED=darwin, FIXTURE_RESULT='skipped').returncode, 0)
                        self.assertNotEqual(run('distribution-gate', EXPECTED='true', DIST_RESULT='success',
                                                DARWIN_REQUIRED='true', DARWIN_RESULT='skipped').returncode, 0)

    def test_pr_only_gates_cannot_report_required_contexts_in_the_merge_queue(self):
        jobs = load('ci-pr.yml')['jobs']
        for job, context in (('native-gate', 'Native / required'), ('distribution-gate', 'required'),
                             ('ffi-gate', 'Mach-O C fixtures (C host)')):
            with self.subTest(job=job):
                self.assertIn("github.event_name == 'pull_request'", jobs[job]['if'])
                self.assertIn(f"github.event_name == 'pull_request' && '{context}' || 'PR-only / {context}'",
                              jobs[job]['name'])

    def test_native_attestation_includes_only_images_with_verified_primary_hashes(self):
        _, verify, attest = load('native.yml')['jobs']['attest']['steps']
        for valid in (True, False):
            with self.subTest(valid=valid), TemporaryDirectory() as work:
                stage = Path(work) / 'stage-a'
                stage.mkdir()
                (stage / 'mio-darwin-arm64').write_bytes(b'darwin')
                (stage / 'mio-windows-amd64.exe').write_bytes(b'windows')
                (stage / 'mio-windows-arm64.exe').write_bytes(b'secondary')
                env = dict(os.environ, DARWIN_SHA=sha256(b'darwin').hexdigest(),
                           WINDOWS_SHA=sha256(b'windows' if valid else b'stale').hexdigest())
                result = subprocess.run(['bash', '-c', verify['run']], cwd=work, env=env,
                                        capture_output=True, text=True)
                if valid:
                    self.assertEqual(result.returncode, 0, result.stderr)
                    subjects = Path(work).glob(attest['with']['subject-path'])
                    self.assertEqual({path.name for path in subjects}, {'mio-darwin-arm64', 'mio-windows-amd64.exe'})
                else:
                    self.assertNotEqual(result.returncode, 0)

    def test_seed_cache_mirrors_the_tracked_file_and_checks_the_pin(self):
        apple = load('ci-pr.yml')['jobs']['apple']
        index = next(i for i, step in enumerate(apple['steps']) if step.get('uses') == 'actions/cache@v4')
        cache, verify = apple['steps'][index:index+2]
        self.assertNotIn('restore-keys', cache['with'])
        self.assertIn('runner.temp', cache['with']['path'])
        self.assertIn('scripts/distribution/seed_evidence.py', cache['with']['key'])
        self.assertLess(verify['run'].index('seed_source.py --check'), verify['run'].index('scripts/ci/run.sh'))


class ArtifactRerunTests(unittest.TestCase):
    def setUp(self):
        work = TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.downloads = Path(work.name) / "downloads"
        self.destination = Path(work.name) / "selected"

    def artifact(self, name, filename, text):
        artifact = self.downloads / name
        artifact.mkdir(parents=True, exist_ok=True)
        (artifact / filename).write_text(text, encoding="utf-8")

    def test_candidate_retry_reuses_its_compiler_from_the_same_run(self):
        name = "distribution-compiler-darwin-arm64"
        self.artifact(f"{name}-125-1", "mio-B", "the successful producer")
        self.artifact(f"{name}-126-2", "mio-B", "a different workflow run")
        self.artifact("distribution-compiler-windows-amd64-125-2", "mio-B.exe", "a different target")
        attempt = select_artifacts(self.downloads, self.destination, name, "125")
        self.assertEqual(attempt, 1)
        self.assertEqual((self.destination / "mio-B").read_text(encoding="utf-8"), "the successful producer")
        self.assertEqual(len(list(self.destination.iterdir())), 1)
        jobs = load("distribution-candidates.yml")["jobs"]
        for job_name, target in (("candidate-darwin", "darwin-arm64"), ("candidate-windows", "windows-amd64")):
            self.assertTrue(any(
                step.get("uses") == "./.github/actions/download-run-artifact"
                and step["with"]["artifact"] == f"distribution-compiler-{target}"
                for step in jobs[job_name]["steps"]
            ))

    def test_summary_uses_latest_numeric_attempt_and_keeps_reused_reports(self):
        self.artifact("native-report-linux-amd64-125-2", "report.json", "old")
        self.artifact("native-report-linux-amd64-125-10", "report.json", "new")
        self.artifact("native-report-darwin-arm64-125-1", "report.json", "reused")
        self.artifact("native-report-windows-amd64-125-1", "report.json", "old")
        self.artifact("native-report-windows-amd64-125-10", "build.log", "no report")
        select_artifacts(self.downloads, self.destination, "native-report-*", "125", group=True)
        self.assertEqual({entry.name for entry in self.destination.iterdir()}, {
            "native-report-linux-amd64-125-10",
            "native-report-darwin-arm64-125-1",
            "native-report-windows-amd64-125-10",
        })
        self.assertFalse((self.destination / "native-report-windows-amd64-125-10" / "report.json").exists())

    def test_required_artifact_from_a_different_run_is_rejected(self):
        self.artifact("native-stage-a-126-2", "mio", "from another workflow run")
        with self.assertRaisesRegex(ValueError, "No artifacts matching"):
            select_artifacts(self.downloads, self.destination, "native-stage-a", "125")
        self.assertFalse(self.destination.exists())


class VersionBranchEligibilityTests(unittest.TestCase):
    def branch_filters(self, name):
        pull_request = triggers(load(name)).get('pull_request')
        if not pull_request:
            return []
        return pull_request.get('branches', []) if isinstance(pull_request, dict) else []

    def test_future_version_archive_branches_are_eligible_for_pull_requests(self):
        for name in ('ci-pr.yml', 'web.yml'):
            with self.subTest(workflow=name):
                filters = self.branch_filters(name)
                self.assertIn('Mio-[0-9]*', filters)
                # A hardcoded list would silently exclude the next version branch.
                self.assertNotIn('Mio-2.1.1', filters)

    def test_release_scope_resolves_versions_in_one_place(self):
        text = (WORKFLOWS / 'distribution-candidates.yml').read_text(encoding='utf-8')
        self.assertIn('import bootstrap, versions', text)
        self.assertIn('versions.verify_dispatch', text)
        self.assertIn('bootstrap.profile_for', text)
        self.assertIn('scripts/distribution/versions.py verify', text)
        self.assertIn('scripts/distribution/bootstrap.py --version', text)
        self.assertNotIn('merge-base --is-ancestor', text)
        self.assertNotIn(r'^\s*if \[\[ "\$MIO_DISTRIBUTION_STABLE_VERSION" =~', text)
        self.assertIn('needs.scope.outputs.kind', text)

    def test_release_scope_publishes_only_from_the_official_repository(self):
        document = load('distribution-pr.yml')
        text = (WORKFLOWS / 'distribution-candidates.yml').read_text(encoding='utf-8')
        self.assertIn("github.repository == 'mio-kobo/mio'", text)
        self.assertEqual(document['permissions'], {'contents': 'read'})
        eligible = [job for job in document['jobs'].values()
                    if job.get('permissions', {}).get('attestations') == 'write']
        self.assertTrue(eligible)
        for job in eligible:
            self.assertEqual(job['permissions'].get('id-token'), 'write')
            self.assertEqual(job['permissions'].get('contents'), 'read')


class PackageManagerWorkflowTests(unittest.TestCase):
    def setUp(self):
        self.text = (WORKFLOWS / 'package-managers.yml').read_text(encoding='utf-8')
        self.document = load('package-managers.yml')

    def test_package_publication_resolves_the_version_archive_branch(self):
        self.assertIn('scripts/distribution/versions.py info', self.text)
        self.assertIn('scripts/distribution/versions.py verify', self.text)
        self.assertNotIn('git merge-base --is-ancestor', self.text)
        self.assertNotIn("origin/Mio-2.1", self.text)
        self.assertIn("github.event.release.tag_name || inputs.tag", self.text)

    def test_release_event_and_dispatch_are_both_supported(self):
        value = triggers(self.document)
        self.assertIn('release', value)
        self.assertEqual(value['release']['types'], ['published'])
        self.assertIn('workflow_dispatch', value)

    def test_publication_stays_behind_environment_and_repository_flags(self):
        jobs = self.document['jobs']
        propose = jobs['propose']
        submit = jobs['chocolatey-submit']
        self.assertEqual(propose.get('environment'), 'package-managers')
        self.assertEqual(submit.get('environment'), 'chocolatey-community')
        self.assertIn("vars.MIO_PACKAGE_PUBLISH_ENABLED == 'true'", str(propose.get('if')))
        self.assertIn("vars.MIO_CHOCOLATEY_PUBLISH_ENABLED == 'true'", str(submit.get('if')))
        self.assertIn('inputs.propose_packages', str(propose.get('if')))
        self.assertIn('needs.prepare.outputs.branch', str(propose.get('if')))
        self.assertIn('needs.prepare.outputs.branch', str(submit.get('if')))
        # Only the privileged jobs mint or consume publication credentials.
        prepare = str(jobs['prepare'])
        self.assertNotIn('secrets.', prepare)
        self.assertNotIn('create-github-app-token', str(jobs['prepare']))

    def test_pr_workflows_do_not_receive_package_credentials(self):
        for name in ('ci-pr.yml', 'web.yml'):
            with self.subTest(workflow=name):
                document = load(name)
                value = triggers(document)
                self.assertIn('pull_request', value)
                self.assertNotIn('secrets.', yaml.safe_dump(document))


class ReleaseDocumentationTests(unittest.TestCase):
    def test_documented_release_command_matches_the_workflow_dispatch(self):
        text = (ROOT / 'docs/distribution/README.md').read_text(encoding='utf-8')
        self.assertIn('gh workflow run distribution-pr.yml', text)
        self.assertIn('--ref v2.1.2', text)
        self.assertIn('-f stable_version=2.1.2', text)
        for phrase in ('version archive branch', 'Trusted bootstrap', 'SHA256SUMS',
                       'Package-manager publication', 'GitHub Release'):
            with self.subTest(phrase=phrase):
                self.assertIn(phrase, text)


if __name__ == '__main__':
    unittest.main()
