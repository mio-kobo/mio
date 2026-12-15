#!/usr/bin/env python3
"""Fail-closed package-manager metadata generation from verified Release assets.

No compiler building, credential handling or remote publishing lives here.
"""
import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'distribution'))
from package import TARGETS, digest, extract, inventory
from seed_evidence import seed_binding, seed_identity
from stable_release import authenticate, docker_archive
from supplemental_evidence import restore_logs
from bootstrap import profile_for
from versions import parse_tag


def stable(tag):
    try:
        version = parse_tag(tag)
    except ValueError as error:
        raise ValueError('requires a stable Mio release tag, never a candidate: ' + str(error)) from error
    if not version.is_stable:
        raise ValueError('requires a stable Mio release tag, never a candidate')
    return str(version)


def immutable(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists() and path.read_bytes() != data:
        raise ValueError('refusing to overwrite different published content: ' + str(path))
    path.write_bytes(data)


def validate(assets, tag, release, source):
    version = stable(tag)
    if release['tag_name'] != tag or release['draft'] or release['prerelease'] or not release['published_at']:
        raise ValueError('published stable GitHub Release required')
    run, kind = authenticate(assets, tag, source)
    if profile_for(version).kind != kind:
        raise ValueError('published evidence does not use the reviewed bootstrap seed profile for this version')
    seed_path = assets / seed_identity(kind).report_name
    seed = json.loads(seed_path.read_text())
    seed_sha = digest(seed_path)
    sums = {}
    for line in (assets / 'SHA256SUMS').read_text().splitlines():
        sha, name = line.split('  ')
        if not re.fullmatch('[0-9a-f]{64}', sha) or Path(name).name != name or name in sums:
            raise ValueError('invalid/duplicate checksum')
        sums[name] = sha
    records = {}
    for target in TARGETS:
        report_path = assets / f'{target}-native-report.json'
        report = json.loads(report_path.read_text())
        inputs = report['distribution_input']
        embedded = inputs.get('embedded_bunko') is True
        hashes = {}
        for flavor in ('core', 'full'):
            name = f'mio-{version}-{target}-{flavor}'
            filename = name + ('.zip' if target == 'windows-amd64' else '.tar.gz')
            archive = assets / filename
            if digest(archive) != sums[filename]:
                raise ValueError('checksum mismatch: ' + filename)
            remote = [a for a in release['assets'] if a['name'] == filename]
            url = f'https://github.com/mio-kobo/mio/releases/download/{tag}/{filename}'
            if len(remote) != 1 or remote[0]['browser_download_url'] != url or remote[0].get('digest') != 'sha256:' + sums[filename]:
                raise ValueError('Release digest/URL mismatch: ' + filename)
            with tempfile.TemporaryDirectory() as temp:
                root = extract(archive, Path(temp) / 'unpacked')
                m = json.loads((root / 'manifest.json').read_text())
                p = json.loads((root / 'provenance.json').read_text())
                if m['version'] != version or m['target'] != target or m['flavor'] != flavor or inventory(root) != m['files']:
                    raise ValueError('payload manifest mismatch')
                expected_embedded = (flavor == 'full') if embedded else False
                if (m['source_sha'] != source or p['source_sha'] != source
                        or p['embedded_bunko'] is not expected_embedded
                        or any(p[k] != m[k] for k in ('version', 'target', 'flavor'))):
                    raise ValueError('source/embedded Bunko mismatch')
                binary = root / 'bin' / ('mio.exe' if target == 'windows-amd64' else 'mio')
                hashes[flavor] = digest(binary)
                if p['compiler_sha256'] != hashes[flavor]:
                    raise ValueError('compiler provenance mismatch')
                payload = {'bin/' + binary.name, 'LICENSE', 'README.md', 'provenance.json'}
                if embedded or flavor == 'core':
                    if set(m['files']) != payload:
                        raise ValueError(flavor.title() + ' contains extra files')
                elif not list((root / 'bunko/kiso').rglob('*.mio')):
                    raise ValueError('Full missing Bunko')
                if embedded and list((root / 'bunko').rglob('*')):
                    raise ValueError(flavor.title() + ' contains an external Bunko tree')
                if digest(report_path) != p['native_report_sha256'] or report['status'] != 'PASS' or report['source_sha'] != source or report['target'] != target:
                    raise ValueError('native report mismatch')
                checks = {c['name']: c for c in report['checks']}
                fixed = ('cli-fixed-point' if flavor == 'full' else 'core-cli-fixed-point') if embedded else 'cli-fixed-point'
                if checks[fixed]['status'] != 'PASS' or checks[fixed]['engine'] != 'native':
                    raise ValueError('native fixed point required: ' + fixed)
                prefix = 'core-cli-' if embedded and flavor == 'core' else 'cli-'
                if any(report['hashes'][prefix + x] != hashes[flavor] for x in 'BCD'):
                    raise ValueError(flavor.title() + ' B/C/D mismatch')
                if any(c['required'] and c['status'] != 'PASS' for c in report['checks']):
                    raise ValueError('required native check not PASS')
                if any(report['run'][key] != run[key] for key in ('id', 'attempt')):
                    raise ValueError('native report does not match the attested run')
                if inputs['source_sha'] != source or inputs['version'] != version:
                    raise ValueError('distribution inputs do not match package provenance')
                for key, value in inputs.items():
                    if key == 'embedded_bunko':
                        if p[key] is not expected_embedded:
                            raise ValueError('distribution inputs do not match package provenance')
                    elif p[key] != value:
                        raise ValueError('distribution inputs do not match package provenance')
                full_sha = report['hashes']['cli-B']
                binding = seed_binding(seed, report, inputs, target, full_sha, seed_sha, kind)
                if embedded:
                    core_sha = report['hashes']['core-cli-B']
                    binding = dict(binding, core_compiler_sha256=core_sha)
                    if p.get('core_compiler_sha256') != core_sha:
                        raise ValueError('Core compiler provenance mismatch')
                if p['trusted_seed'] != binding:
                    raise ValueError('package provenance does not bind the trusted seed report')
            records[target, flavor] = dict(filename=filename, sha=sums[filename], url=url, root=name)
        if embedded and hashes['core'] == hashes['full']:
            raise ValueError('Core/Full compilers are identical')
        if not embedded and hashes['core'] != hashes['full']:
            raise ValueError('legacy Core/Full compilers differ')
        evidence = json.loads((assets / f'{target}-verification.json').read_text())
        if evidence['status'] != 'PASS' or evidence['target'] != target or not evidence['checks'] or any(c['status'] != 'PASS' for c in evidence['checks']):
            raise ValueError('distribution validation required')
        if evidence['archives'] != {r['filename']: r['sha'] for (t, f), r in records.items() if t == target}:
            raise ValueError('distribution evidence not bound to archives')
    docker = json.loads((assets / 'docker-verification.json').read_text())
    image = docker_archive(version)
    if (docker['status'] != 'PASS' or docker['source_sha'] != source
            or docker['full_archive_sha256'] != records['linux-amd64', 'full']['sha']
            or docker['archive_sha256'] != sums[image] or not docker['checks']
            or any(c['status'] != 'PASS' for c in docker['checks'])):
        raise ValueError('Docker offline validation must match Linux Full')
    for flavor in ('core', 'full'):
        filename = f'mio-{version}-windows-amd64-{flavor}-setup.exe'
        sha = sums[filename]
        url = f'https://github.com/mio-kobo/mio/releases/download/{tag}/{filename}'
        remote = [a for a in release['assets'] if a['name'] == filename]
        if digest(assets / filename) != sha or len(remote) != 1 or remote[0]['browser_download_url'] != url or remote[0].get('digest') != 'sha256:' + sha:
            raise ValueError('Windows installer Release digest/URL mismatch')
        records['windows-installer', flavor] = dict(filename=filename, sha=sha, url=url)
    return version, records


def formula(version, flavor, r, local=False):
    name, klass, other = ('mio', 'Mio', 'mio-core') if flavor == 'full' else ('mio-core', 'MioCore', 'mio')
    url = r['url']
    return f'''class {klass} < Formula
  desc "Programming language with native compilation ({flavor})"
  homepage "https://github.com/mio-kobo/mio"
  url "{url}"
  version "{version}"
  sha256 "{r['sha']}"
  license "MIT"
  depends_on arch: :arm64
  depends_on :macos
  conflicts_with "{other}", because: "both provide the mio command"

  def install
    libexec.install Dir["*"]
    bin.install_symlink libexec/"bin/mio"
  end

  test do
    assert_match "{version}", shell_output("#{{bin}}/mio version")
    (testpath/"hello.mio").write 'chant("hello from Mio");'
    system bin/"mio", "build", "hello.mio", "--target=darwin-arm64", "-o", "hello"
    assert_equal "hello from Mio\\n", shell_output("./hello")
    (testpath/"math.mio").write 'yobu "kiso/math"; chant(math.abs(-9));'
    {('system bin/"mio", "check", "math.mio"' if flavor == 'full' else 'assert_match "E_BUNKO_MISSING", shell_output("#{bin}/mio check math.mio 2>&1", 1)')}
  end
end
'''


def windows_product_code(flavor):
    appid = str(uuid.uuid5(uuid.NAMESPACE_URL, 'https://github.com/mio-kobo/mio/windows/' + flavor)).upper()
    return '{' + appid + '}_is1'


def winget(version, flavor, r):
    ident = 'MioKobo.Mio' + ('.Core' if flavor == 'core' else '')
    alias = 'mio' if flavor == 'full' else 'mio-core'
    common = dict(PackageIdentifier=ident, PackageVersion=version, ManifestVersion='1.12.0')
    return ident, {
        'yaml': dict(common, DefaultLocale='en-US', ManifestType='version'),
        'locale.en-US.yaml': dict(common, PackageLocale='en-US', Publisher='Mio Kobo', PackageName='Mio' + (' Core' if flavor == 'core' else ''), License='MIT', LicenseUrl='https://github.com/mio-kobo/mio/blob/Mio-2.1/LICENSE', PackageUrl='https://github.com/mio-kobo/mio', ShortDescription='Mio programming language', ManifestType='defaultLocale'),
        'installer.yaml': dict(common, InstallerType='inno', Scope='user', ProductCode=windows_product_code(flavor), InstallerSwitches=dict(Silent='/VERYSILENT /SUPPRESSMSGBOXES /NORESTART /SP-', SilentWithProgress='/SILENT /SUPPRESSMSGBOXES /NORESTART /SP-', Log='/LOG="<LOGPATH>"', InstallLocation='/DIR="<INSTALLPATH>"'), UpgradeBehavior='install', Commands=[alias], Installers=[dict(Architecture='x64', InstallerUrl=r['url'], InstallerSha256=r['sha'].upper())], ManifestType='installer')}


def manifest_yaml(value):
    import yaml
    kind = value['ManifestType']
    schema = f'https://aka.ms/winget-manifest.{kind}.1.12.0.schema.json'
    return '# yaml-language-server: $schema=' + schema + '\n' + yaml.safe_dump(value, sort_keys=False)


def generate(version, records, output):
    for flavor in ('core', 'full'):
        name = 'mio' if flavor == 'full' else 'mio-core'
        immutable(output / 'homebrew/Formula' / (name + '.rb'), formula(version, flavor, records['darwin-arm64', flavor]).encode())
        ident, manifests = winget(version, flavor, records['windows-installer', flavor])
        folder = output / 'winget/manifests/m' / Path(*ident.split('.')) / version
        for suffix, value in manifests.items():
            immutable(folder / (ident + '.' + suffix), manifest_yaml(value).encode())


def deb(archive, output, version, flavor, test_version=None):
    if test_version is None:
        stable('v' + version)
    name, other = ('mio', 'mio-core') if flavor == 'full' else ('mio-core', 'mio')
    with tempfile.TemporaryDirectory() as temp:
        base = Path(temp)
        root = extract(archive, base / 'extracted')
        m = json.loads((root / 'manifest.json').read_text())
        if m['target'] != 'linux-amd64' or m['flavor'] != flavor or m['version'] != version or inventory(root) != m['files']:
            raise ValueError('invalid Debian payload')
        stage = base / 'stage'
        dest = stage / 'usr/lib' / name
        dest.parent.mkdir(parents=True)
        shutil.copytree(root, dest)
        (stage / 'usr/bin').mkdir(parents=True)
        (stage / 'usr/bin/mio').symlink_to('../lib/' + name + '/bin/mio')
        icons_dir = Path(__file__).resolve().parents[2] / 'assets/icons'
        if icons_dir.is_dir():
            apps_dir = stage / 'usr/share/icons/hicolor/256x256/apps'
            mime_icons_dir = stage / 'usr/share/icons/hicolor/256x256/mimetypes'
            mime_pkg_dir = stage / 'usr/share/mime/packages'
            apps_dir.mkdir(parents=True, exist_ok=True)
            mime_icons_dir.mkdir(parents=True, exist_ok=True)
            mime_pkg_dir.mkdir(parents=True, exist_ok=True)
            if (icons_dir / 'mio-app-256.png').is_file():
                shutil.copy2(icons_dir / 'mio-app-256.png', apps_dir / 'mio.png')
            for src_name, dst_name in (
                ('mio-file.png', 'text-x-mio.png'),
                ('test-file.png', 'text-x-mio-test.png'),
                ('mochi-file.png', 'application-x-mochi.png'),
            ):
                if (icons_dir / src_name).is_file():
                    shutil.copy2(icons_dir / src_name, mime_icons_dir / dst_name)
            (mime_pkg_dir / 'mio.xml').write_text(
                '<?xml version="1.0" encoding="UTF-8"?>\n'
                '<mime-info xmlns="http://www.freedesktop.org/standards/shared-mime-info">\n'
                '  <mime-type type="text/x-mio-test">\n'
                '    <comment>Mio Test Source</comment>\n'
                '    <glob pattern="*_test.mio" weight="60"/>\n'
                '  </mime-type>\n'
                '  <mime-type type="text/x-mio">\n'
                '    <comment>Mio Source Code</comment>\n'
                '    <glob pattern="*.mio" weight="50"/>\n'
                '  </mime-type>\n'
                '  <mime-type type="application/x-mochi">\n'
                '    <comment>Mochi Bytecode</comment>\n'
                '    <glob pattern="*.mochi"/>\n'
                '  </mime-type>\n'
                '</mime-info>\n',
                encoding='utf-8',
            )
        control = stage / 'DEBIAN'
        control.mkdir()
        (control / 'control').write_text(f'Package: {name}\nVersion: {test_version or version}\nArchitecture: amd64\nMaintainer: Mio Kobo <maintainers@mio-lang.org>\nSection: devel\nPriority: optional\nConflicts: {other}\nReplaces: {other}\nHomepage: https://github.com/mio-kobo/mio\nDescription: Mio programming language ({flavor})\n')
        for hook in ('postinst', 'postrm'):
            hook_path = control / hook
            hook_path.write_text(
                '#!/bin/sh\nset -e\n'
                'if command -v update-mime-database >/dev/null 2>&1; then\n'
                '  update-mime-database /usr/share/mime >/dev/null 2>&1 || true\n'
                'fi\n'
                'if command -v gtk-update-icon-cache >/dev/null 2>&1; then\n'
                '  gtk-update-icon-cache -f -t /usr/share/icons/hicolor >/dev/null 2>&1 || true\n'
                'fi\n',
                encoding='utf-8',
            )
            hook_path.chmod(0o755)
        output.mkdir(parents=True, exist_ok=True)
        target = output / f'{name}_{test_version or version}_amd64.deb'
        built = base / target.name
        subprocess.run(['dpkg-deb', '--root-owner-group', '--build', str(stage), str(built)], check=True, env=dict(os.environ, SOURCE_DATE_EPOCH='0'))
        immutable(target, built.read_bytes())


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--assets', type=Path, required=True)
    p.add_argument('--tag', required=True)
    p.add_argument('--release', type=Path, required=True)
    p.add_argument('--source-sha', required=True)
    p.add_argument('--output', type=Path, required=True)
    a = p.parse_args()
    # Release-event reruns use their original workflow, which invokes this
    # entry point from the repository default branch.
    restore_logs(a.assets, a.tag, a.source_sha)
    version, records = validate(a.assets, a.tag, json.loads(a.release.read_text()), a.source_sha)
    generate(version, records, a.output)
    for flavor in ('core', 'full'):
        deb(a.assets / records['linux-amd64', flavor]['filename'], a.output / 'apt/pool/main/m/mio', version, flavor)
    print('PASS: six stable archives, native/seed/distribution evidence; metadata generated')

if __name__ == '__main__':
    main()
