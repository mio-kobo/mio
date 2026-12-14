#!/usr/bin/env python3
"""Plan pull-request CI from the complete git diff of the tested merge commit."""
import argparse
from fnmatch import fnmatchcase
import json
import os
from pathlib import Path
import subprocess

ROOT = Path(__file__).resolve().parents[2]
PRIMARY = ("darwin-arm64", "linux-amd64")
FOLLOWERS = {
    "darwin-arm64": dict(target="darwin-arm64", command="darwin", runner="macos-15",
                         image="mio-darwin-arm64", sha_output="darwin_arm64"),
    "windows-amd64": dict(target="windows-amd64", command="windows", runner="windows-2025",
                          image="mio-windows-amd64.exe", sha_output="windows_amd64"),
}
PLATFORM_PATHS = {
    "darwin-arm64": (
        "bunko/kiso/aot/macho/*", "bunko/kiso/aot/cabi/darwin.mio",
        "bunko/kiso/aot/lower/cabi_darwin.mio", "bunko/kiso/aot/lower/dylib.mio",
        "bunko/kiso/aot/lower/flight_recorder.mio", "bunko/kiso/ffi/darwin/*",
        "bunko/kiso/runtime/os/darwin/*", "selfhost/pipeline/cabi_darwin.mio",
        "selfhost/pipeline/dylib*.mio", "selfhost/trace/*", "selfhost/cli/trace.mio",
        "tests/ffi/darwin-arm64/*", "tests/ffi/dylib/*", "tests/runtime-flight-recorder/*",
        "benchmarks/ffi/darwin/*", "native-tests/darwin.*",
        "scripts/package_managers/build_macos_app.sh", "scripts/ci/test_darwin_baseline.py",
    ),
    "linux-amd64": (
        "bunko/kiso/aot/lowerlinux/lowerlinux.mio", "bunko/kiso/aot/lowerlinux/shared.mio",
        "bunko/kiso/aot/lowerlinux/cabi_sysv*.mio", "bunko/kiso/aot/lower/linuxabi*.mio",
        "bunko/kiso/aot/lower/nativefs/reactor_linux.mio", "bunko/kiso/aot/elf/*",
        "bunko/kiso/aot/elfdso/*", "bunko/kiso/aot/elfdyn/*", "bunko/kiso/aot/elfrel/*",
        "bunko/kiso/ffi/linux/*", "bunko/kiso/runtime/os/linux/*", "selfhost/pipeline/cabi_sysv.mio",
        "selfhost/pipeline/shared_linux*.mio", "selfhost/linux-compiler/*", "selfhost/native-aot-linux/*",
        "tests/ffi/linux-amd64/*", "tests/ffi/linux-amd64-dynamic/*", "tests/shared/linux-amd64/*",
        "tests/linux-compat/*", "examples/linux-amd64/*", "benchmarks/ffi/linux*",
    ),
    "darwin-amd64": (
        "bunko/kiso/aot/machox64/*", "bunko/kiso/aot/lowerlinux/darwinabi*.mio",
        "bunko/kiso/aot/lowerlinux/runtime_reactor_darwin.mio", "selfhost/darwin-amd64-compiler/*",
        "selfhost/native-aot-darwin-amd64/*", ".github/workflows/native-darwin-amd64.yml",
    ),
    "linux-arm64": (
        "bunko/kiso/aot/linuxarm64/*", "selfhost/linux-arm64-compiler/*",
        "selfhost/native-aot-linux-arm64/*", ".github/workflows/native-arm64.yml",
    ),
    "windows-amd64": (
        "bunko/kiso/aot/lowerwin/*", "bunko/kiso/aot/lowerwinrt/*", "bunko/kiso/aot/lower/winabi*.mio",
        "bunko/kiso/aot/pe/*", "bunko/kiso/aot/winconsole/*", "bunko/kiso/aot/win64abi/*",
        "selfhost/windows-compiler/*", "selfhost/native-aot-windows/*", "tests/windows-dll/*",
        "tests/ffi/windows-amd64/*", "examples/windows-amd64/*",
        "scripts/package_managers/windows.py", ".github/workflows/windows-amd64.yml",
    ),
    "windows-arm64": (
        "bunko/kiso/aot/winarm64/*", "selfhost/windows-arm64-compiler/*",
        "selfhost/native-aot-windows-arm64/*", ".github/workflows/native-windows-arm64.yml",
    ),
}
ARM64 = (
    "bunko/kiso/aot/arm64/*", "bunko/kiso/aot/lower/lower.mio",
    "bunko/kiso/aot/lower/worker_roots.mio", "bunko/kiso/aot/lower/generational.mio",
)
DISTRIBUTION = (
    "scripts/distribution/*", "scripts/package_managers/*", "packaging/*", "docker/*",
    ".github/actions/download-run-artifact/*", ".github/workflows/distribution-pr.yml",
    ".github/workflows/distribution-candidates.yml",
    ".github/workflows/package-manager-tests.yml", ".github/workflows/package-managers.yml",
    ".github/workflows/release.yml", ".github/workflows/release-candidate.yml", "VERSION",
)
SETUP = (".github/actions/setup-mio/*", ".github/actions/test-setup-mio/*", ".github/workflows/setup-mio-action.yml")
WEB = (".github/workflows/web.yml", "scripts/web/*", "web/*", "cmd/mio-wasm/*")


def matches(path, patterns):
    return any(fnmatchcase(path, pattern) for pattern in patterns)


def documentation(path):
    return matches(path, ("docs/*", "*.md", "LICENSE*", ".github/ISSUE_TEMPLATE/*",
                          ".github/PULL_REQUEST_TEMPLATE/*", ".github/FUNDING.yml"))


def git(*args):
    return subprocess.check_output(["git", *args], cwd=ROOT, timeout=30)


def changed_paths(base, head, merge_group=False):
    if git("rev-parse", "--verify", head + "^{commit}") != git("rev-parse", "HEAD"):
        raise ValueError("head does not match checkout")
    # A PR checkout is GitHub's tested merge commit. Its first parent is the
    # base SHA. Validate that invariant before diffing, including in shallow clones.
    if merge_group:
        git("merge-base", "--is-ancestor", base, head)
    elif git("rev-parse", "--verify", head + "^1").decode().strip() != base:
        raise ValueError("base does not match the tested merge commit")
    return [p.decode("utf-8") for p in git("diff", "--name-only", "--no-renames", "-z",
                                            base, head, "--").split(b"\0") if p]


def route(paths, event="pull_request", comprehensive=False):
    selected = set()
    distribution = web = setup = False
    sources = [p for p in paths if not documentation(p)]
    docs_only = event == "pull_request" and not comprehensive and bool(paths) and not sources
    if event != "pull_request" or comprehensive or not paths:
        selected.update(PLATFORM_PATHS if comprehensive or event != "workflow_dispatch" else PRIMARY)
        distribution = web = setup = True
    else:
        for path in sources:
            specific = {target for target, patterns in PLATFORM_PATHS.items() if matches(path, patterns)}
            if specific:
                selected.update(specific)
            elif matches(path, DISTRIBUTION):
                distribution = True
            elif matches(path, SETUP):
                setup = True
            elif matches(path, WEB):
                web = True
            elif matches(path, ARM64):
                selected.add("darwin-arm64")
            else:
                selected.update(PRIMARY)
                web = True
    targets = [target for target in PLATFORM_PATHS if target in selected]
    followers = [entry for target, entry in FOLLOWERS.items() if target in selected]
    windows_packaging = ("scripts/package_managers/windows.py" in sources or
                        (event == "pull_request" and not paths))
    return dict(docs_only=docs_only, targets=targets, distribution=distribution, web=web, setup=setup,
                windows_packaging=windows_packaging,
                bootstrap=bool(followers or "linux-amd64" in selected), followers=followers)


def pr_paths(base, head, merge_group=False):
    try:
        return changed_paths(base, head, merge_group)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        print(f"::warning::PR diff unavailable, using full coverage ({type(error).__name__})")
        return []


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--event", default=os.environ.get("GITHUB_EVENT_NAME", "pull_request"))
    parser.add_argument("--base", default=os.environ.get("BASE_SHA", ""))
    parser.add_argument("--head", default=os.environ.get("GITHUB_SHA", "HEAD"))
    parser.add_argument("--comprehensive", action="store_true")
    parser.add_argument("--paths", nargs="+", help="simulate a PR with these paths")
    args = parser.parse_args()
    paths = args.paths
    if paths is None:
        paths = pr_paths(args.base, args.head) if args.event == "pull_request" else []
    result = route(paths, args.event, args.comprehensive)
    print(json.dumps(result))
    if os.environ.get("GITHUB_OUTPUT"):
        with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as stream:
            for field in ("docs_only", "distribution", "web", "setup", "bootstrap", "windows_packaging"):
                print(f"{field}={json.dumps(result[field])}", file=stream)
            print("targets=" + json.dumps(result["targets"]), file=stream)
            print("followers=" + json.dumps({"include": result["followers"]}), file=stream)
            windows = [job for job in result["followers"] if job["target"] == "windows-amd64"]
            print("windows_followers=" + json.dumps({"include": windows}), file=stream)
            print("cross_targets=" + ",".join(entry["target"] for entry in result["followers"]), file=stream)
            print("targets_csv=" + ",".join(result["targets"]), file=stream)


if __name__ == "__main__":
    main()
