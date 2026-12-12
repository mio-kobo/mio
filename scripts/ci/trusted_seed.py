#!/usr/bin/env python3
"""Build stable distribution inputs from a pinned Darwin ARM64 bootstrap seed."""
import argparse
import http.client
import os
from pathlib import Path
import re
import shutil
import sys
from urllib.error import URLError

import native_bootstrap
from native_platforms import (ROOT, Report, brief, cli_build,
                              cli_chain, run, sha256, verify_host)
from seed_source import SeedUnavailable, download_seed, verify_macho_arm64
from seed_evidence import (ACTIVE_SEED_KIND, CROSS_TARGETS, GF4, SEED_KINDS, seed_logs, uses_bootstrap_stage,
                           REPOSITORY, WORKFLOW, release_context, seed_identity, seed_record,
                           stable_version, valid_run)


# The frozen seed's historical self-builds took roughly 19–23 minutes on
# Darwin ARM64. Keep the existing seed-build budget. The generated stages
# and cross builds use the shorter current compiler timeout.
SEED_BUILD_TIMEOUT = 7200


def signed_generation(report, name, image):
    try:
        verify_macho_arm64(image)
    except (OSError, ValueError) as error:
        return report.check('signature-' + name, 'FAIL', 'host', str(error))
    prefix = report.exec_prefix
    try:
        report.exec_prefix = []
        code, out, err, _ = run(report, 'signature-' + name, ['/usr/bin/codesign', '--verify', '--strict', image])
    finally:
        report.exec_prefix = prefix
    return report.check('signature-' + name, 'PASS' if code == 0 else 'FAIL', 'host',
                        brief(err or out), sha256=sha256(image))


def verify(output, local_seed=None, kind=ACTIVE_SEED_KIND):
    identity = seed_identity(kind)
    default_sha = seed_identity(ACTIVE_SEED_KIND).sha256
    report = Report('darwin-arm64', output, require_seed=True)
    report.data.update(schema_version=2, suite=f'trusted-{kind}-distribution',
                       seed=dict(status='NOT_RUN', sha256=identity.sha256 if identity else default_sha))
    inputs = report.data.get('distribution_input', {})
    version = inputs.get('version', '')
    source = report.data['source_sha']
    staged = uses_bootstrap_stage(version, kind)
    report.data['schema_version'] = 3 if staged else 2
    inputs_match = (stable_version(version) and inputs.get('embedded_bunko') is True
                    and re.fullmatch(r'[0-9a-f]{40}', source) and inputs.get('source_sha') == source)
    if not report.check('distribution-input', 'PASS' if inputs_match else 'FAIL', 'host',
                        '' if inputs_match else 'stable disposable checkout with the exact source commit required'):
        return 1

    actions = os.environ.get('GITHUB_ACTIONS') == 'true'
    if actions or local_seed is None:
        ref = os.environ.get('GITHUB_REF')
        workflow_ref = f'{REPOSITORY}/{WORKFLOW}@{ref}'
        context = dict(repository=os.environ.get('GITHUB_REPOSITORY'),
                       workflow=WORKFLOW if os.environ.get('GITHUB_WORKFLOW_REF') == workflow_ref else None,
                       event=os.environ.get('GITHUB_EVENT_NAME'), ref=ref,
                       runner_environment=os.environ.get('RUNNER_ENVIRONMENT'))
        authorized = (actions and local_seed is None and context == release_context(version)
                      and os.environ.get('GITHUB_SHA') == source and valid_run(report.data['run']))
        if not report.check('release-context', 'PASS' if authorized else 'FAIL', 'host',
                            '' if authorized else 'hosted seed retrieval requires dispatch on the exact stable tag'):
            return 1
        report.data['authorization'] = context

    if not verify_host(report):
        return 1
    if local_seed is None and (os.environ.get('RUNNER_OS'), os.environ.get('RUNNER_ARCH')) != ('macOS', 'ARM64'):
        report.check('hosted-runner', 'FAIL', 'host', 'expected GitHub macOS/ARM64 runner metadata')
        return 1

    work = report.output / 'work'
    work.mkdir(mode=0o700)
    seed = work / (identity.asset_name if kind != GF4 else 'gf4')
    try:
        if local_seed is None:
            if identity is None:
                raise SeedUnavailable(f'no approved immutable Mio release asset for {kind}')
            download_seed(identity, seed)
            report.data['seed'].update(seed_record(identity, kind), status='NOT_RUN')
            report.check('seed-source', 'PASS', 'host')
        else:
            if not local_seed.is_file():
                raise SeedUnavailable(f'local seed executable not found: {local_seed}')
            shutil.copyfile(local_seed, seed)
            report.data['seed']['source'] = 'local-seed'
            report.check('seed-source', 'PASS', 'host')
    except (SeedUnavailable, URLError, TimeoutError) as error:
        reason = str(error) if isinstance(error, SeedUnavailable) else 'seed source could not be reached'
        report.check('seed-source', 'NOT_RUN', 'host', reason)
        return 2
    except (OSError, ValueError, http.client.HTTPException) as error:
        report.data['seed']['status'] = 'FAIL'
        reason = str(error) if type(error) is ValueError else 'seed retrieval or copy failed'
        report.check('seed-source', 'FAIL', 'host', reason)
        return 1

    report.data['seed']['status'] = 'FAIL'
    if not report.check('seed-pin', 'PASS' if sha256(seed) == report.data['seed']['sha256'] else 'FAIL', 'host'):
        return 1
    try:
        verify_macho_arm64(seed)
    except ValueError as error:
        report.check('seed-arch', 'FAIL', 'host', str(error))
        return 1
    if local_seed is None:
        code, out, err, _ = run(report, 'seed-release-attestation',
                               ['gh', 'release', 'verify-asset', identity.tag, seed, '--repo', REPOSITORY],
                               timeout=120)
        if not report.check('seed-release-attestation', 'PASS' if code == 0 else 'FAIL', 'host', brief(err or out)):
            return 1
    code, out, err, _ = run(report, 'seed-signature', ['/usr/bin/codesign', '--verify', '--strict', seed])
    if not report.check('seed-signature', 'PASS' if code == 0 else 'FAIL', 'host', brief(err or out)):
        return 1
    # The existing production sandbox denies network, source writes and
    # execution outside the seed and generated output directories.
    report.exec_prefix = native_bootstrap.sandbox(ROOT, seed, work)
    seed.chmod(0o500)
    first = work / 'mio-A'
    if staged:
        for name, image, command in native_bootstrap.stages(ROOT, seed, work):
            is_stage = name == 'bootstrap-stage'
            label = 'seed-build-stage' if is_stage else 'stage-build-A'
            builder = identity.sha256 if is_stage else report.hashes['bootstrap-stage']
            code, out, err, seconds = run(report, label, command, timeout=SEED_BUILD_TIMEOUT)
            ok = code == 0 and image.is_file()
            if not report.check(label, 'PASS' if ok else 'FAIL', 'native', '' if ok else f'exit {code}: {brief(err or out)}',
                                built_by_sha256=builder, package=native_bootstrap.PACKAGE if is_stage else 'selfhost/cli',
                                seconds=round(seconds, 1)):
                return 1
            if not signed_generation(report, 'stage' if is_stage else 'A', image):
                return 1
            image.chmod(0o700)
            report.hashes[name] = sha256(image)
    else:
        code, out, err, seconds = run(report, 'seed-build-A',
                              [seed, 'build', 'selfhost/cli', '--bunko-root', ROOT / 'bunko', '-o', first],
                              timeout=SEED_BUILD_TIMEOUT)
        if not report.check('seed-build-A', 'PASS' if code == 0 and first.is_file() else 'FAIL', 'native',
                            f'exit {code}: {brief(err or out)}', seconds=round(seconds, 1)):
            return 1
        first.chmod(0o700)
        report.hashes['cli-A'] = sha256(first)
    compiler = cli_chain(report, first, report.target, work, validate_image=signed_generation if staged else None)
    if compiler is None:
        return 1
    for target in CROSS_TARGETS:
        first = work / f'cross-B-{target}'
        second = work / f'cross-C-{target}'
        ok_b, reason_b, _ = cli_build(report, f'cross-B-{target}', compiler, 'selfhost/cli', target, first)
        ok_c, reason_c, _ = cli_build(report, f'cross-C-{target}', work / 'mio-C', 'selfhost/cli', target, second)
        hash_b = sha256(first) if ok_b else ''
        hash_c = sha256(second) if ok_c else ''
        match = bool(hash_b) and hash_b == hash_c
        reason = reason_b if not ok_b else reason_c if not ok_c else 'Darwin B and C produced different images'
        if not report.check('cross-stage-a ' + target, 'PASS' if match else 'FAIL', 'native',
                            '' if match else reason, B=hash_b, C=hash_c):
            return 1
        report.hashes['stage-a-' + target] = hash_b
    report.data['logs'] = {name: sha256(report.logs / name) for name in seed_logs(version, kind)
                           if local_seed is None or name != 'seed-release-attestation.log'}
    report.data['seed']['status'] = 'PASS'
    report.save()
    return 0


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--seed', choices=SEED_KINDS, default=ACTIVE_SEED_KIND)
    parser.add_argument('--local-seed', type=Path, help='Local seed executable outside GitHub Actions only (verified against pinned SHA-256 and signature)')
    args = parser.parse_args()
    result = verify(args.output, args.local_seed, args.seed)
    (args.output / 'report.json').rename(args.output / f'trusted-{args.seed}-report.json')
    sys.exit(result)
