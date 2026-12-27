#!/usr/bin/env python3
"""Native verification of the pure-Mio toolchain on darwin-arm64, linux-amd64 and windows-amd64.

Engines are recorded separately for native execution, build and PE inspection, the Go reference VM
("reference") and the Go-hosted bootstrap host ("go-hosted"). Statuses are PASS, FAIL, SKIP, NOT_RUN and NOT_APPLICABLE
(a check that does not exist on that platform, with the reason); only PASS counts as passed.

  linux    Stage A of the native compiler is lowered by the pure-Mio backend running in the Go reference VM (go-hosted,
           NOT a trusted Native Seed). Native A->B->C->D compiler and CLI fixed points, native `mio test`, Runtime ABI
           contract (default and --gc-stress) with the VM differential, then the darwin-arm64 and windows-amd64 Stage A
           CLIs are cross-built by the native Linux CLI (twice, by two generations, which must agree).
  darwin   On macos-15. Stage A = the cross-built CLI (SHA-256 checked against the Linux manifest). Native B->C->D,
  windows  native `mio test`, Runtime ABI contract and differential. A == B (cross build equals native build) is required.
           Windows also runs the two TCP echo examples as separate native processes.
  summary  Combines the platform reports; fails unless every required check is PASS.

This candidate suite does not use the trusted Native V21 seed. Stable distribution verifies it separately.
Python only starts processes, compares bytes and writes JSON; it generates no code.
"""
import argparse
import hashlib
import json
import os
import platform
import re
import shutil
import signal
import struct
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import examples_native

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests/windows-amd64"))
from verify_pe import verify_thread_imports, verify_winsock

sys.path.insert(0, str(ROOT / "scripts/distribution"))
from seed_evidence import NATIVE_V21, seed_identity
from prepare import CORE_ACCESSORS, FULL_ACCESSORS, RESOURCE_API, RESOURCE_DATA, embed_bunko

NATIVE_V21_SHA256 = seed_identity(NATIVE_V21).sha256

STARTED = time.monotonic()
# Wall-clock budget for one platform (below the job timeout) so a slow host still uploads a complete report.
BUDGET_SECONDS = int(os.environ.get("MIO_NATIVE_BUDGET_SECONDS", "6600"))
TARGETS = {"linux": "linux-amd64", "linux-arm64": "linux-arm64", "darwin-amd64": "darwin-amd64", "windows-arm64": "windows-arm64", "darwin": "darwin-arm64", "windows": "windows-amd64"}
# Go-hosted Stage A programs per Linux target: the self-contained compiler program, its lowering driver and its messages.
LINUX_PROFILES = {
    "linux-amd64": dict(compiler="selfhost/linux-compiler", stage_a="selfhost/native-aot-linux", tag="linux-compiler", aot="native-aot-linux"),
    "linux-arm64": dict(compiler="selfhost/linux-arm64-compiler", stage_a="selfhost/native-aot-linux-arm64", tag="linux-arm64-compiler", aot="native-aot-linux-arm64"),
    "darwin-amd64": dict(compiler="selfhost/darwin-amd64-compiler", stage_a="selfhost/native-aot-darwin-amd64", tag="darwin-amd64-compiler", aot="native-aot-darwin-amd64"),
    "windows-arm64": dict(compiler="selfhost/windows-arm64-compiler", stage_a="selfhost/native-aot-windows-arm64", tag="windows-arm64-compiler", aot="native-aot-windows-arm64"),
}
EXPECTED_HOST = {"linux-amd64": ("Linux", ("x86_64", "amd64")), "linux-arm64": ("Linux", ("aarch64", "arm64")), "darwin-amd64": ("Darwin", ("x86_64", "amd64")), "windows-arm64": ("Windows", ("arm64", "aarch64")), "darwin-arm64": ("Darwin", ("arm64", "aarch64")),
                 "windows-amd64": ("Windows", ("amd64", "x86_64"))}
EXE = {"windows-amd64": ".exe", "windows-arm64": ".exe"}
# macos-15 单 job 内部并行度：编译与独立 verify suite 共用，避免把 runner 打满。
CI_INNER_WORKERS = 3


def is_windows(target):
    return target in ("windows-amd64", "windows-arm64")
TCP_PACKAGE = "bunko/kiso/net/tcp"
# Packages whose native primitives exist only on some targets (the other targets reject the program at build time or
# report the operation unsupported). On every other target the package is reported NOT_RUN -- never PASS -- and is not a
# required check; it becomes required there only when that target's backend lands (see docs/async-networking.md).
TARGET_ONLY_PACKAGES = {"bunko/kiso/thread": ("linux-amd64", "darwin-arm64", "linux-arm64", "darwin-amd64", "windows-amd64", "windows-arm64"), "bunko/kiso/net/tcp_async": ("linux-amd64", "darwin-arm64", "linux-arm64", "darwin-amd64", "windows-amd64", "windows-arm64"), "bunko/kiso/reactor": ("linux-amd64", "darwin-arm64", "linux-arm64", "darwin-amd64"), "bunko/kiso/reactor/threaded": ("linux-amd64", "darwin-arm64", "linux-arm64", "darwin-amd64"), "bunko/kiso/ffi/linux": ("linux-amd64",)}
ECHO_SERVER = "examples/tcp_echo_server.mio"
ECHO_CLIENT = "examples/tcp_echo_client.mio"

# The parser pool test imports thread primitives even when the CLI parses inline.
TARGET_ONLY_PACKAGES["selfhost/shio/parallel"] = ("linux-amd64", "darwin-arm64")

# 即使只运行纯 Mio 测试，GPU 包也要通过 C ABI 声明检查。
TARGET_ONLY_PACKAGES["bunko/kiso/gpu"] = ("darwin-arm64", "linux-amd64", "linux-arm64")


def sha256(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def parallel_map(fn, items, workers=CI_INNER_WORKERS):
    """按输入顺序收集结果；单任务不建线程池。"""
    items = list(items)
    if not items:
        return []
    if len(items) == 1 or workers <= 1:
        return [fn(item) for item in items]
    with ThreadPoolExecutor(max_workers=workers) as pool:
        return list(pool.map(fn, items))


class Report:
    def __init__(self, target, output, require_seed=False):
        self.target, self.output = target, Path(output).resolve()
        self.output.mkdir(parents=True, exist_ok=True)
        self.logs = self.output / "logs"
        self.logs.mkdir(exist_ok=True)
        self.checks, self.hashes = [], {}
        self._lock = threading.Lock()
        self.run_examples = False
        self.exec_prefix = []
        self.require_seed = require_seed
        self.data = dict(schema_version=1, suite="native-platforms", target=target,
                         source_sha=source_revision(),
                         runner=dict(os=os.environ.get("RUNNER_OS", ""), arch=os.environ.get("RUNNER_ARCH", ""),
                                     name=os.environ.get("RUNNER_NAME", ""), image=os.environ.get("ImageOS", ""),
                                     image_version=os.environ.get("ImageVersion", ""),
                                     system=platform.system(), machine=platform.machine(), platform=platform.platform()),
                         run=dict(id=os.environ.get("GITHUB_RUN_ID", ""), attempt=os.environ.get("GITHUB_RUN_ATTEMPT", ""),
                                  url="%s/%s/actions/runs/%s" % (os.environ.get("GITHUB_SERVER_URL", ""),
                                                                 os.environ.get("GITHUB_REPOSITORY", ""),
                                                                 os.environ.get("GITHUB_RUN_ID", ""))),
                         seed=dict(status="NOT_RUN", sha256=NATIVE_V21_SHA256,
                                   reason="the candidate suite does not use the trusted Native V21 Seed; "
                                          "Stage A comes from the Go-hosted reference VM and is not seed-verified"),
                         checks=self.checks, hashes=self.hashes)
        inputs = ROOT / "distribution-input.json"
        if inputs.is_file():
            self.data["distribution_input"] = json.loads(inputs.read_text())

    def check(self, name, status, engine, reason="", required=True, **extra):
        item = dict(name=name, status=status, engine=engine, required=required, reason=reason)
        item.update(extra)
        with self._lock:
            self.checks.append(item)
            print("%-15s %-34s %-10s %s" % (status, name, engine, reason), flush=True)
            self._write()
        return status == "PASS"

    def save(self):
        with self._lock:
            self._write()

    def _write(self):
        failed = [c["name"] for c in self.checks if c["required"] and c["status"] != "PASS"]
        status = "FAIL" if failed else "PASS"
        if self.require_seed and self.data["seed"]["status"] != "PASS":
            status = ("FAIL" if self.data["seed"]["status"] == "FAIL"
                      or any(c["status"] == "FAIL" for c in self.checks) else "NOT_RUN")
        self.data["status"] = status
        self.data["failed_required"] = failed
        (self.output / "report.json").write_text(json.dumps(self.data, indent=2) + "\n")


def git(*args):
    try:
        return subprocess.run(["git", *args], cwd=ROOT, capture_output=True, text=True, check=True).stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        return ""


def source_revision():
    return git("rev-parse", "HEAD") or os.environ.get("GITHUB_SHA", "")


def run(report, label, argv, cwd=ROOT, stdin=None, timeout=1800, env=None):
    """Runs a process, keeps its output in logs/<label>.log; returns (exit code or None on timeout, stdout, stderr)."""
    argv = [*report.exec_prefix, *argv]
    started = time.monotonic()
    environment = dict(os.environ, MIO_BUNKO=str(ROOT / "bunko"))
    for name, value in (env or {}).items():
        if value is None:
            environment.pop(name, None)
        else:
            environment[name] = str(value)
    try:
        proc = subprocess.run([str(a) for a in argv], cwd=cwd, input=stdin, capture_output=True, timeout=timeout, env=environment)
        code, out, err = proc.returncode, proc.stdout, proc.stderr
    except subprocess.TimeoutExpired as error:
        code, out, err = None, error.stdout or b"", (error.stderr or b"") + b"\n[timed out]"
    except OSError as error:
        # The image could not even be started (for example WinError 193, an invalid executable): a failure with its reason.
        code, out, err = -1, b"", ("cannot start the process: %s" % error).encode()
    seconds = time.monotonic() - started
    with open(report.logs / (label + ".log"), "wb") as stream:
        stream.write(("$ %s\n[cwd %s] [exit %s] [%.1fs]\n" % (" ".join(str(a) for a in argv), cwd, code, seconds)).encode())
        stream.write(b"--- stdout\n" + out + b"\n--- stderr\n" + err)
    return code, out.decode(errors="replace"), err.decode(errors="replace"), seconds


def run_sampled(report, label, argv, timeout, sample_after=10, cwd=ROOT):
    """Like run(), for macOS: a program that is still running after sample_after seconds gets a `sample` of all its threads' call stacks (kept in the
    log of this run, after its output), then it is waited for until the timeout. Returns what run() returns."""
    argv = [*report.exec_prefix, *argv]
    environment = dict(os.environ, MIO_BUNKO=str(ROOT / "bunko"))
    started = time.monotonic()
    sampled = ""
    proc = subprocess.Popen([str(a) for a in argv], cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=environment)
    try:
        out, err = proc.communicate(timeout=min(sample_after, timeout))
        code = proc.returncode
    except subprocess.TimeoutExpired:
        if sample_after >= timeout:   # no sample wanted before the limit: the limit is the end of the run
            proc.kill()
            out, err = proc.communicate()
            code = None
            err = (err or b"") + b"\n[timed out]"
            seconds = time.monotonic() - started
            with open(report.logs / (label + ".log"), "wb") as stream:
                stream.write(("$ %s\n[cwd %s] [exit %s] [%.1fs]\n" % (" ".join(str(a) for a in argv), cwd, code, seconds)).encode())
                stream.write(b"--- stdout\n" + (out or b"") + b"\n--- stderr\n" + (err or b""))
            return code, (out or b"").decode(errors="replace"), (err or b"").decode(errors="replace"), seconds
        try:
            taken = subprocess.run(["/usr/bin/sample", str(proc.pid), "3", "-mayDie"], capture_output=True, timeout=90)
            sampled = taken.stdout.decode(errors="replace")[:200000] + taken.stderr.decode(errors="replace")[:2000]
        except (OSError, subprocess.TimeoutExpired) as error:
            sampled = "sample failed: %s" % error
        try:
            out, err = proc.communicate(timeout=max(1, timeout - sample_after - 3))
            code = proc.returncode
        except subprocess.TimeoutExpired:
            proc.kill()
            out, err = proc.communicate()
            code = None
            err = (err or b"") + b"\n[timed out]"
    seconds = time.monotonic() - started
    with open(report.logs / (label + ".log"), "wb") as stream:
        stream.write(("$ %s\n[cwd %s] [exit %s] [%.1fs]\n" % (" ".join(str(a) for a in argv), cwd, code, seconds)).encode())
        stream.write(b"--- stdout\n" + (out or b"") + b"\n--- stderr\n" + (err or b""))
        if sampled:
            stream.write(b"\n--- sample (taken after %d s while the program was still running)\n" % sample_after + sampled.encode())
    return code, (out or b"").decode(errors="replace"), (err or b"").decode(errors="replace"), seconds


def brief(text, limit=300):
    text = " ".join(text.split())
    return text[-limit:]


def verify_host(report):
    system, machines = EXPECTED_HOST[report.target]
    actual = (platform.system(), platform.machine().lower())
    ok = actual[0] == system and actual[1] in machines
    return report.check("runner-os-arch", "PASS" if ok else "FAIL", "host",
                        "" if ok else "expected %s/%s, runner is %s/%s" % (system, machines[0], actual[0], actual[1]),
                        detected="%s/%s" % actual)


CLI_BUILD_TIMEOUT = 1500  # a self-build that needs longer is reported FAIL (with its log), never left to hang the job


def peak_rss_mib(err):
    """Peak RSS from macOS `/usr/bin/time -l` (bytes) or GNU `time -v` (KiB); 0 when absent."""
    match = re.search(r"(\d+)\s+maximum resident set size", err)
    if match:
        return int(match.group(1)) // (1024 * 1024)
    match = re.search(r"Maximum resident set size \(kbytes\): (\d+)", err)
    return int(match.group(1)) // 1024 if match else 0


def cli_build(report, label, cli, entry, target, output, extra=(), cwd=ROOT, env=None):
    argv = [cli, "build", entry, "--target=" + target, "-o", output, *extra]
    if not report.exec_prefix and platform.system() == "Darwin" and Path("/usr/bin/time").exists():
        argv = ["/usr/bin/time", "-l", *argv]  # resource usage only; the build itself is unchanged
    code, out, err, seconds = run(report, label, argv, cwd=cwd, timeout=CLI_BUILD_TIMEOUT, env=env)
    ok = code == 0 and Path(output).is_file()
    if ok and not is_windows(target):
        os.chmod(output, 0o755)
    reason = "timed out after %ds" % CLI_BUILD_TIMEOUT if code is None else "exit %s: %s" % (code, brief(err or out))
    rss = peak_rss_mib(err)
    if rss:
        reason += " (peak RSS %d MiB)" % rss
    print("    %s: %.1fs%s" % (label, seconds, ", peak RSS %d MiB" % rss if rss else ""), flush=True)
    return ok, reason, seconds


def full_source(report, work):
    """Give native CI a disposable Full tree while keeping local builds Core."""
    if "distribution_input" in report.data:
        return ROOT
    if not hasattr(report, "full_source"):
        source = Path(tempfile.mkdtemp(prefix="full-source-", dir=work))
        shutil.copytree(ROOT / "selfhost", source / "selfhost",
                        ignore=shutil.ignore_patterns(RESOURCE_DATA.name))
        shutil.copytree(ROOT / "bunko", source / "bunko")
        embed_bunko(source)
        report.full_source = source
    return report.full_source


def copy_core_selfhost(source):
    shutil.copytree(ROOT / "selfhost", source / "selfhost",
                    ignore=shutil.ignore_patterns(RESOURCE_DATA.name))
    api = source / RESOURCE_API
    text = api.read_text(encoding="utf-8")
    if FULL_ACCESSORS in text:
        api.write_bytes(text.replace(FULL_ACCESSORS, CORE_ACCESSORS).encode("utf-8"))


def cli_chain(report, first, target, work, engine="native", checks=False, validate_image=None):
    """first builds selfhost/cli -> B, B -> C, C -> D for `target`; requires B == C == D. Returns the path of B."""
    suffix = EXE.get(target, "")
    source = full_source(report, work)
    paths = {"A": Path(first)}
    for previous, name in (("A", "B"), ("B", "C"), ("C", "D")):
        output = work / ("mio-%s%s" % (name, suffix))
        ok, reason, seconds = cli_build(report, "cli-" + name, paths[previous], "selfhost/cli", target, output, cwd=source)
        if not report.check("cli-stage-" + name, "PASS" if ok else "FAIL", engine,
                            "" if ok else "%s could not build stage %s: %s" % (previous, name, reason),
                            seconds=round(seconds, 1), built_by=previous, detail=reason if ok else ""):
            return None
        if validate_image is not None and not validate_image(report, name, output):
            return None
        paths[name] = output
        report.hashes["cli-" + name] = sha256(output)
    same = sha256(paths["B"]) == sha256(paths["C"]) == sha256(paths["D"])
    report.check("cli-fixed-point", "PASS" if same else "FAIL", engine, "" if same else "B, C and D differ",
                 B=report.hashes["cli-B"], C=report.hashes["cli-C"], D=report.hashes["cli-D"])
    if same and checks:
        cli_checks(report, paths["B"], target, work)
    return paths["B"] if same else None


def cli_checks(report, cli, target, work):
    """Locale, help, theme and machine-output checks on the native CLI itself."""
    ansi = "\x1b["
    def check(name, argv, code=0, contains=(), absent=(), env=None):
        actual, out, err, _ = run(report, "cli-" + name, [cli, *argv], cwd=work, timeout=180, env=env)
        text = out + err
        problems = []
        if actual != code:
            problems.append("exit %s" % actual)
        for value in contains:
            if value not in text:
                problems.append("missing %r" % value)
        for value in absent:
            if value in text:
                problems.append("unexpected %r" % value)
        return report.check("cli-i18n-" + name, "PASS" if not problems else "FAIL", "native",
                            "" if not problems else brief(", ".join(problems)), detail=brief(text))
    check("japanese", ["--lang", "ja-JP", "help"], contains=("使用方法", "コマンド"), absent=(ansi,), env={"NO_COLOR": None, "CI": None})
    check("chinese-build", ["--lang", "zh-CN", "--color=never", "help", "build"],
          contains=("从 Mio 源码构建原生可执行文件", "mio build <source>"), absent=(ansi,))
    check("region-fallback", ["--lang", "fr-CA", "help", "build"], contains=("Construire", "mio build <source>"), absent=(ansi,))
    check("explicit-color", ["--color=always", "--theme=dark", "help"], contains=(ansi,), env={"NO_COLOR": "1", "TERM": "xterm-256color"})
    check("no-color", ["--color=never", "help"], absent=(ansi,), env={"NO_COLOR": None, "CI": None})
    check("auto-no-color", ["help"], absent=(ansi,), env={"NO_COLOR": "1", "CI": None})
    check("unknown-command", ["--lang", "zh-CN", "help", "missing-command"], code=2, contains=("E_COMMAND", "未知命令"))
    distribution = report.data.get("distribution_input")
    if distribution is None:
        version = (ROOT / "VERSION").read_text(encoding="utf-8").strip() + "-dev"
    else:
        version = distribution["version"]
    check("version", ["--lang", "en-US", "--version"], contains=(f"mio v{version} (",))
    bad = work / "i18n-machine-bad.mio"
    bad.write_text('chant(missing_symbol);\n', encoding="utf-8")
    check("machine-json", ["--lang", "ja-JP", "--color=always", "check", str(bad), "--format=json"], code=1,
          contains=('"code":', '"severity":"error"'), absent=(ansi, "不明な"))
    check("lsp-help-fr", ["--lang=fr-FR", "lsp", "--help"],
          contains=("Utilisation: mio lsp", "--bunko-root"), absent=(ansi,))
    missing_bunko = work / "i18n-nonexistent-bunko"
    check("bunko-root-de", ["--lang=de-DE", "check", str(bad), "--bunko-root", str(missing_bunko)], code=2,
          contains=("E_BUNKO_ROOT", "Bunko-Verzeichnis", "kiso/", str(missing_bunko)), absent=(ansi,))
    check("diagnostic-fr", ["--lang=fr-FR", "--color=never", "check", str(bad)], code=1,
          contains=("erreur[", "missing_symbol"), absent=(ansi,))
    # Frontend accepts this source; the native backend rejects the 600-value
    # expression frame. The original E_LOWER detail must survive localization.
    backend = work / "i18n-backend-failure.mio"
    backend.write_text("kaku values = [%s];\nchant(values[0]);\n" % ",".join(str(index) for index in range(600)),
                       encoding="utf-8")
    output = work / "i18n-backend-failure.bin"
    check("backend-error", ["--lang", "en-US", "build", str(backend), "--target=darwin-arm64", "-o", str(output)], code=1,
          contains=("E_LOWER 6 / 0",))
    check("backend-verbose", ["--lang", "en-US", "build", str(backend), "--target=darwin-arm64", "--verbose", "-o", str(output)], code=1,
          contains=("E_LOWER 6 / 0", "cause: source analysis failed"))
    check("backend-json", ["--lang", "en-US", "--color=always", "build", str(backend), "--target=darwin-arm64", "--format=json", "-o", str(output)],
          code=1, contains=('"code":"E0401"', '"message":"E_LOWER 6 / 0"'), absent=(ansi,))


def core_chain(report, full_cli, target, work, checks=False):
    """Build the Core variant with the external Bunko facade with the verified Full compiler.
    The source copy is disposable; Core must remain byte-identical across its own stages."""
    source = work / "core-source"
    if source.exists():
        shutil.rmtree(source)
    copy_core_selfhost(source)
    suffix = EXE.get(target, "")
    paths = {"full": Path(full_cli)}
    for previous, name in (("full", "B"), ("B", "C"), ("C", "D")):
        output = work / ("mio-core-%s%s" % (name, suffix))
        ok, reason, seconds = cli_build(report, "core-cli-" + name, paths[previous], "selfhost/cli", target, output, cwd=source)
        if not report.check("core-cli-stage-" + name, "PASS" if ok else "FAIL", "native",
                            "" if ok else "%s could not build Core stage %s: %s" % (previous, name, reason),
                            seconds=round(seconds, 1), built_by=previous, detail=reason if ok else ""):
            return None
        report.hashes["core-cli-" + name] = sha256(output)
        paths[name] = output
    same = sha256(paths["B"]) == sha256(paths["C"]) == sha256(paths["D"])
    report.check("core-cli-fixed-point", "PASS" if same else "FAIL", "native", "" if same else "Core B, C and D differ",
                 B=report.hashes["core-cli-B"], C=report.hashes["core-cli-C"], D=report.hashes["core-cli-D"])
    if same and checks:
        cli_checks(report, paths["B"], target, work)
    return paths["B"] if same else None


def embedded_checks(report, full, core, target, work):
    """Exercise embedded and external Bunko resolution without modifying the repository."""
    suffix = EXE.get(target, "")
    base = work / "embedded-bunko"
    if base.exists():
        shutil.rmtree(base)
    (base / "cwd").mkdir(parents=True)
    def install(binary, name):
        root = base / name
        (root / "bin").mkdir(parents=True)
        cli = root / "bin" / ("mio.exe" if is_windows(target) else "mio")
        shutil.copyfile(binary, cli)
        if not is_windows(target):
            cli.chmod(0o755)
        return root, cli
    full_root, full_cli = install(full, "full")
    # A legacy adjacent tree must not displace the embedded default.
    (full_root / "bunko/kiso").mkdir(parents=True)
    core_root, core_cli = install(core, "core")
    cwd = base / "cwd"
    all_source = cwd / "all.mio"
    all_source.write_text("""yobu "kiso/math";
yobu "kiso/string";
yobu "kiso/array";
yobu "kiso/bytes";
yobu "kiso/io";
yobu "kiso/fs";
yobu "kiso/encoding/json";
yobu "kiso/regexp";
yobu "kiso/crypto/sha256";
yobu "kiso/os";
yobu "kiso/net/tcp";
chant(math.abs(-9));
chant(string.concat("a","b"));
kaku xs: []int64=[1,2]; array.push(xs,3); chant(len(xs));
kaku data: []uint8=[uint8(104),uint8(105)]; chant(bytes.equal(data,data));
kaku reader=io.reader_from_bytes(data); kaku dst: []uint8=[uint8(0),uint8(0)]; chant(io.read_full(reader,dst,0,2).count);
chant(fs.exists("all.mio"));
chant(json.parse(string.to_bytes("{}")).error);
chant(regexp.matches(regexp.compile("a+"),"aaa"));
chant(len(sha256.sum(data)));
chant(os.monotonic_ms()>=0);
chant(len(tcp.ipv4(uint8(127),uint8(0),uint8(0),uint8(1),0).octets));
""", encoding="utf-8")
    math_source = cwd / "math.mio"
    math_source.write_text('yobu "kiso/math"; chant(math.abs(-9));\n', encoding="utf-8")
    image = cwd / ("all" + suffix)
    code, out, err, _ = run(report, "full-embedded-build", [full_cli, "build", all_source, "--target=" + target, "-o", image],
                            cwd=cwd, env={"MIO_BUNKO": None})
    executed = ""
    if code == 0 and image.is_file():
        if not is_windows(target):
            image.chmod(0o755)
        run_code, executed, run_err, _ = run(report, "full-embedded-run", [image], cwd=cwd, env={"MIO_BUNKO": None})
        code = run_code if run_code != 0 else code
        err += run_err
    expected = ["9", "ab", "3", "hai", "2", "hai", "", "hai", "32", "hai", "4"]
    report.check("full-embedded-runtime", "PASS" if code == 0 and [line.strip() for line in executed.splitlines()] == expected else "FAIL",
                 "native", "" if code == 0 else "embedded build/run failed: " + brief(err or out), output=executed)
    transitive = cwd / "transitive.mio"
    transitive.write_text('yobu "kiso/string"; chant(string.concat("x","y"));\n', encoding="utf-8")
    code, out, err, _ = run(report, "full-embedded-transitive-check", [full_cli, "check", transitive], cwd=cwd, env={"MIO_BUNKO": None})
    report.check("full-embedded-transitive", "PASS" if code == 0 else "FAIL", "native", "" if code == 0 else brief(err or out))
    code, out, err, _ = run(report, "core-no-embedded", [core_cli, "check", math_source], cwd=cwd, env={"MIO_BUNKO": None})
    ok = code != 0 and "E_BUNKO_MISSING" in out + err
    report.check("core-no-embedded", "PASS" if ok else "FAIL", "native",
                 "" if ok else "Core unexpectedly resolved embedded Bunko" if code == 0 else brief(err or out))
    code, out, err, _ = run(report, "core-external-root", [core_cli, "check", math_source, "--bunko-root", ROOT / "bunko"],
                            cwd=cwd, env={"MIO_BUNKO": None})
    report.check("core-external-root", "PASS" if code == 0 else "FAIL", "native", "" if code == 0 else brief(err or out))
    # Adjacent executable-relative discovery remains available to Core.
    shutil.copytree(ROOT / "bunko", core_root / "bunko")
    code, out, err, _ = run(report, "core-adjacent", [core_cli, "check", math_source], cwd=cwd, env={"MIO_BUNKO": None})
    report.check("core-adjacent", "PASS" if code == 0 else "FAIL", "native", "" if code == 0 else brief(err or out))
    (core_root / "bunko").rename(core_cli.parent / "bunko")
    code, out, err, _ = run(report, "core-executable-sibling", [core_cli, "check", math_source], cwd=cwd,
                            env={"MIO_BUNKO": None})
    report.check("core-executable-sibling", "PASS" if code == 0 else "FAIL", "native",
                 "" if code == 0 else brief(err or out))
    # An invalid explicit root must beat the embedded table and valid adjacent tree.
    code, out, err, _ = run(report, "explicit-root-precedence", [full_cli, "check", math_source, "--bunko-root", cwd / "missing"],
                            cwd=cwd, env={"MIO_BUNKO": ROOT / "bunko"})
    ok = code != 0 and "E_BUNKO_ROOT" in out + err
    report.check("explicit-root-precedence", "PASS" if ok else "FAIL", "native",
                 "" if ok else "invalid explicit root fell back to embedded Bunko", output=brief(err or out))
    missing = cwd / "missing.mio"
    missing.write_text('yobu "kiso/not/a/package";\n', encoding="utf-8")
    code, out, err, _ = run(report, "invalid-module-diagnostic", [full_cli, "check", missing], cwd=cwd, env={"MIO_BUNKO": None})
    ok = code != 0 and "kiso/not/a/package" in out + err
    report.check("invalid-module-diagnostic", "PASS" if ok else "FAIL", "native",
                 "" if ok else "missing module was accepted", output=brief(err or out))


LINUX_FFI_EMBEDDED = """yobu "kiso/ffi/linux";
kaku libc = linux.open_system("libc.so.6");
kaku abs = linux.symbol(libc, "abs", "i:i");
chant(linux.call_i_i(abs, int32(-42)));
chant(linux.call_i_ii(abs, int32(1), int32(2)));
chant(linux.last_error());
chant(linux.close(libc));
chant(linux.call_i_i(abs, int32(-7)));
chant(linux.last_error());
"""


def linux_ffi_embedded(report, full, core, work):
    """kiso/ffi/linux from the Full compiler's embedded Bunko only: an isolated copy of the Full CLI, no MIO_BUNKO and no adjacent tree,
    builds and runs a program that loads libc by name, makes a gated call, is refused a mismatched call and a call after close. Core, which
    embeds nothing, must report the package as missing instead of resolving it."""
    base = work / "linux-ffi-embedded"
    if base.exists():
        shutil.rmtree(base)
    (base / "bin").mkdir(parents=True)
    cli = base / "bin" / "mio"
    shutil.copyfile(full, cli)
    cli.chmod(0o755)
    source = base / "ffi.mio"
    source.write_text(LINUX_FFI_EMBEDDED, encoding="utf-8")
    image = base / "ffi"
    code, out, err, _ = run(report, "linux-ffi-embedded-build", [cli, "build", source, "-o", image], cwd=base, env={"MIO_BUNKO": None})
    executed = ""
    if code == 0 and image.is_file():
        image.chmod(0o755)
        code, executed, run_err, _ = run(report, "linux-ffi-embedded-run", [image], cwd=base, env={"MIO_BUNKO": None})
        err += run_err
    expected = ["42", "0", "E_FFI_SIGNATURE the call does not match the resolved signature", "", "0", "E_FFI_CLOSED the library was closed"]
    lines = [line.strip() for line in executed.splitlines()]
    report.check("linux-ffi-embedded", "PASS" if code == 0 and lines == expected else "FAIL", "native",
                 "" if code == 0 and lines == expected else "exit %s: %s | %s" % (code, brief(executed), brief(err or out)), output=executed)
    code, out, err, _ = run(report, "linux-ffi-core-no-embedded", [core, "check", source], cwd=base, env={"MIO_BUNKO": None})
    ok = code != 0 and "E_BUNKO_MISSING" in out + err
    report.check("linux-ffi-core-no-embedded", "PASS" if ok else "FAIL", "native",
                 "" if ok else "Core resolved kiso/ffi/linux without a Bunko tree" if code == 0 else brief(err or out))


def executable_format(image, target):
    data = Path(image).read_bytes()
    if target.startswith("linux"):
        machine = {"linux-amd64": 62, "linux-arm64": 183}[target]
        return data[:6] == b"\x7fELF\x02\x01" and int.from_bytes(data[18:20], "little") == machine
    if target.startswith("darwin"):
        cpu = {"darwin-amd64": 0x01000007, "darwin-arm64": 0x0100000C}[target]
        return (data[:4] == b"\xcf\xfa\xed\xfe" and int.from_bytes(data[4:8], "little") == cpu
                and int.from_bytes(data[12:16], "little") == 2)
    machine = {"windows-amd64": 0x8664, "windows-arm64": 0xAA64}[target]
    pe = int.from_bytes(data[0x3C:0x40], "little")
    return (data[:2] == b"MZ" and pe >= 0x40 and data[pe:pe + 4] == b"PE\0\0"
            and int.from_bytes(data[pe + 4:pe + 6], "little") == machine
            and data[pe + 24:pe + 26] == b"\x0b\x02")


def check_executable_format(report, label, image, target):
    ok = executable_format(image, target)
    return report.check(label, "PASS" if ok else "FAIL", "host",
                        "" if ok else "unexpected executable format or architecture for " + target)


def secondary_smoke(report, cli, target, work):
    report.check("comprehensive-native-suite", "NOT_RUN", "native",
                 "secondary PR smoke: full bootstrap, platform suites and differential run in Full and release qualification",
                 required=False)
    if check_executable_format(report, "cli-image-format", cli, target):
        smoke(report, cli, target, work, inspect_image=True)
        packages = ("bunko/kiso/fs", TCP_PACKAGE)
        if target == "darwin-amd64":
            # lowerlinux 的分配器测试使用 reference VM 不支持的进程 API。
            packages += ("bunko/kiso/aot/lowerlinux",)
        native_mio_test(report, cli, skips_allowed=False, target=target, packages=packages)
        os_process_protocol(report, cli, work)
        thread_checks(report, cli, target, work / "threads")
    return finish(report)


def smoke(report, cli, target, work, label_prefix="", inspect_image=False):
    Path(work).mkdir(parents=True, exist_ok=True)
    code, out, err, _ = run(report, label_prefix + "cli-version", [cli, "--version"])
    report.check(label_prefix + "cli-version", "PASS" if code == 0 and out.startswith("mio ") else "FAIL", "native",
                 "" if code == 0 else "exit %s: %s" % (code, brief(err)), output=out.strip())
    project = work / "hello"
    project.mkdir(exist_ok=True)
    (project / "main.mio").write_text('chant("hello from the native Mio CLI");\nkaku n = 0; kaku i = 1;\n'
                                      'aida (i <= 100) { n = n + i; i = i + 1; }\nchant(n);\n')
    image = work / ("hello-image" + EXE.get(target, ""))
    ok, reason, _ = cli_build(report, label_prefix + "hello-build", cli, str(project / "main.mio"), target, image)
    if not ok:
        return report.check(label_prefix + "cli-hello", "FAIL", "native", "build " + reason)
    if inspect_image and not check_executable_format(report, label_prefix + "hello-image-format", image, target):
        return False
    code, out, err, _ = run(report, label_prefix + "hello-run", [image], cwd=work)
    want = "hello from the native Mio CLI\n5050\n"
    ok = code == 0 and out == want
    return report.check(label_prefix + "cli-hello", "PASS" if ok else "FAIL", "native", "" if ok else "exit %s, stdout %r" % (code, out[:200]))


def windows_ffi_checks(report, cli):
    output = report.output / "windows-c-ffi"
    code, out, err, _ = run(report, "windows-c-ffi", [sys.executable, ROOT / "tests/ffi/windows-amd64/run.py", "--mio", cli, "--output", output, "--check-embedded"], timeout=1800)
    status, detail = "FAIL", brief(err or out)
    try:
        result = json.loads((output / "report.json").read_text(encoding="utf-8"))
        status = result["status"]
        if code != 0 and status == "PASS":
            status = "FAIL"
        if code == 0 and status != "PASS":
            status = "FAIL"
        detail = "; ".join(c["name"] + ":" + c["status"] for c in result["checks"] if c["status"] != "PASS")
        report.hashes["windows-c-ffi"] = result["hashes"]
    except (OSError, ValueError, KeyError):
        pass
    report.check("windows-c-ffi", status, "native", detail)
    dynamic = report.output / "windows-dynamic-ffi"
    code, out, err, _ = run(report, "windows-dynamic-ffi", [sys.executable, ROOT / "native-tests/run.py", "--mio", cli, "--output", dynamic, "--check-embedded"], timeout=1800)
    detail = brief(err or out)
    status = "FAIL"
    try:
        result = json.loads((dynamic / "report.json").read_text(encoding="utf-8"))
        failures = [c for c in result["checks"] if c["status"] == "FAIL"]
        status = "PASS" if code == 0 and not failures else "FAIL"
        detail = "; ".join(c["name"] + ":" + c["status"] for c in failures)
        report.hashes["windows-dynamic-ffi"] = result.get("hashes", {})
    except (OSError, ValueError, KeyError):
        pass
    report.check("windows-dynamic-ffi", status, "native", detail)


def windows_tcp_pe(report, image, label, threads=False):
    try:
        data = image.read_bytes()
        symbols = verify_winsock(data)
        if threads:
            symbols.extend(verify_thread_imports(data))
    except (OSError, ValueError, struct.error, StopIteration) as error:
        return report.check(label, "FAIL", "pe-static", str(error))
    return report.check(label, "PASS", "pe-static", imports=symbols, sha256=sha256(image))


def windows_tcp_echo_checks(report, results, output):
    """Keep the Winsock PR gate, using the same pair and results as the Full example suite."""
    pair = [item for item in results if item["name"] in examples_native.TCP]
    for item in pair:
        role = "server" if item["name"] == "tcp_echo_server.mio" else "client"
        built = item["image_built"]
        report.check(f"windows-tcp-echo-{role}-build", "PASS" if built else "FAIL", "native-build",
                     "" if built else item["reason"], exit_code=item["build_exit_code"],
                     log=(output / item["logs"]["build.log"]).relative_to(report.output).as_posix())
    ok = len(pair) == 2 and all(item["status"] == "PASS" for item in pair)
    report.check("windows-tcp-echo", "PASS" if ok else "FAIL", "native",
                 "; ".join(f'{item["name"]}: {item["reason"]}' for item in pair if item["status"] != "PASS"),
                 results=(output / "results.json").relative_to(report.output).as_posix())


def windows_tcp_wildcard(report, cli, work):
    image = work / "tcp-wildcard.exe"
    label = "windows-tcp-wildcard"
    ok, reason, _ = cli_build(report, label + "-build", cli, "tests/windows-amd64/tcp_wildcard.mio", report.target, image)
    if not ok:
        return report.check(label, "FAIL", "native", "build " + reason)
    code, out, err, _ = run(report, label, [image], cwd=work, timeout=15)
    ok = code == 0 and out == "tcp wildcard: ok\n" and not err
    return report.check(label, "PASS" if ok else "FAIL", "native",
                        "" if ok else "exit %s: %s" % (code, brief(out + err)))


def windows_thread_tcp(report, cli, work):
    """验证线程镜像的 Winsock IAT 和阻塞时的 GC 协议。"""
    image = work / "thread-tcp.exe"
    label = "windows-amd64-thread-tcp"
    ok, reason, _ = cli_build(report, label + "-build", cli, "tests/windows-amd64/thread_tcp.mio",
                              report.target, image, extra=("--gc-stress",))
    if not ok:
        return report.check(label, "FAIL", "native", "build " + reason)
    windows_tcp_pe(report, image, label + "-pe", threads=True)
    code, out, err, _ = run(report, label, [image], cwd=work, timeout=30)
    ok = code == 0 and out == "threaded tcp: ok\n" and not err
    return report.check(label, "PASS" if ok else "FAIL", "native",
                        "" if ok else "exit %s: %s" % (code, brief(out + err)))


def mio_run_protocol(report, cli, work):
    """`mio run` builds for the host (the default target) and starts the program with the given arguments: the same
    argument strings (spaces, empty, quotes, backslashes, UTF-8) and the program's exit status on every platform."""
    project = work / "run-protocol"
    project.mkdir(parents=True, exist_ok=True)
    (project / "args.mio").write_text(
        'yobu "kiso/os";\nyobu "kiso/string";\n'
        'kaku args = os.arguments(); kaku i = 1;\n'
        'aida (i < len(args)) { chant(string.concat("[", string.concat(args[i], "]"))); i = i + 1; }\n'
        'os.exit(len(args) + 40);\n', encoding="utf-8")
    values = ["a b", "", 'q"x', "back\\\\", 'tr\\"q', "end\\", "\u65e5\u672c\u8a9e x"]
    code, out, err, _ = run(report, "mio-run-protocol", [cli, "run", "args.mio", "--", *values], cwd=project)
    expected = "".join("[%s]\n" % value for value in values)
    ok = code == len(values) + 41 and out.replace("\r\n", "\n") == expected
    report.check("mio-run-protocol", "PASS" if ok else "FAIL", "native",
                 "" if ok else "exit %s (expected %d), stdout %r, stderr %r" % (code, len(values) + 41, out[:300], brief(err)))


def os_process_protocol(report, cli, work):
    """kiso/os process operations with a real child, built for the host: spawn passes the argument strings unchanged and
    returns the child's exit status, a program that cannot be started reports 127, and exec replaces the caller
    (Windows: starts, waits and exits with the child's status), so the caller's exit status is the child's."""
    project = work / "os-process"
    project.mkdir(parents=True, exist_ok=True)
    child, parent = project / ("child" + EXE.get(report.target, "")), project / ("parent" + EXE.get(report.target, ""))
    (project / "child.mio").write_text(
        'yobu "kiso/os";\nyobu "kiso/string";\n'
        'kaku args = os.arguments(); kaku i = 1;\n'
        'aida (i < len(args)) { chant(string.concat("<", string.concat(args[i], ">"))); i = i + 1; }\n'
        'os.exit(len(args) + 20);\n', encoding="utf-8")
    (project / "parent.mio").write_text(
        'yobu "kiso/os";\n'
        'kaku args = os.arguments(); kaku child = args[1]; kaku missing = args[2];\n'
        'chant(os.spawn(child, [child, "a b", "", "q\\"x", "\u65e5\u672c"]));\n'
        'chant(os.spawn(missing, [missing]));\n'
        'os.exec(child, [child, "exec"]);\n'
        'chant("exec returned");\n', encoding="utf-8")
    built = all(cli_build(report, "os-process-" + name, cli, str(project / (name + ".mio")), report.target, image)[0]
                for name, image in (("child", child), ("parent", parent)))
    if not built:
        return report.check("os-process-protocol", "FAIL", "native", "the protocol programs did not build")
    code, out, err, _ = run(report, "os-process-protocol", [parent, child, project / "no-such-program"], cwd=project)
    expected = "<a b>\n<>\n<q\"x>\n<\u65e5\u672c>\n25\n127\n<exec>\n"
    ok = code == 22 and out.replace("\r\n", "\n") == expected
    reason = "" if ok else "exit %s (expected 22), stdout %r, stderr %r" % (code, out[:300], brief(err))
    # stdin readiness: a pipe holding data, and an empty pipe whose writer is closed (end of file), are both ready.
    reader = project / ("stdin" + EXE.get(report.target, ""))
    (project / "stdin.mio").write_text('yobu "kiso/os";\nchant(os.stdin_wait(5000));\nchant(os.stdin_ready());\n', encoding="utf-8")
    if ok and cli_build(report, "os-process-stdin", cli, str(project / "stdin.mio"), report.target, reader)[0]:
        for label, data in (("data", b"x\n"), ("eof", b"")):
            code, out, err, _ = run(report, "os-process-stdin-" + label, [reader], cwd=project, stdin=data)
            if code != 0 or out.replace("\r\n", "\n") != "1\n1\n":
                ok, reason = False, "stdin %s: exit %s, stdout %r (expected 1, 1), stderr %r" % (label, code, out, brief(err))
                break
    elif ok:
        ok, reason = False, "the stdin program did not build"
    report.check("os-process-protocol", "PASS" if ok else "FAIL", "native", reason)


def mio_test_protocol(report, cli, work):
    """mio test builds one image per package and selects each test by argument: a failing assertion must still fail
    exactly that test, passing tests must pass, the exit status must be non-zero, and --run must select tests."""
    project = work / "test-protocol"
    (project / "mixed").mkdir(parents=True, exist_ok=True)
    link = project / "bunko"
    if not link.exists() and platform.system() != "Windows":  # MIO_BUNKO (run) names the library on every host
        link.symlink_to(ROOT / "bunko", target_is_directory=True)
    (project / "mixed" / "m_test.mio").write_text(
        'yobu "kiso/testing";\n'
        'waza test_good() -> unit { testing.expect(1 + 1 == 2, "math"); }\n'
        'waza test_bad() -> unit { testing.expect(1 == 2, "one is not two"); }\n'
        'waza test_also_good() -> unit { testing.expect(hai, "ok"); }\n'
        'waza test_failed() -> unit { testing.fail("explicit failure"); }\n'
        'waza test_skipped() -> unit { testing.skip("not on this host"); }\n')
    code, out, err, _ = run(report, "mio-test-protocol-all", [cli, "test", "mixed"], cwd=project)
    text = out + err
    ok = (code != 0 and "Tests complete: 2 passed, 2 failed" in text and "FAIL: test_bad" in text and
          "assertion failed: one is not two" in text and "PASS: test_good" in text and "PASS: test_also_good" in text and
          "FAIL: test_failed" in text and "explicit failure" in text and "Tests skipped: 1" in text and
          "PASS: test_skipped" not in text)
    code2, out2, err2, _ = run(report, "mio-test-protocol-filter", [cli, "test", "mixed", "--run=good"], cwd=project)
    ok2 = code2 == 0 and "Tests complete: 2 passed, 0 failed" in out2 + err2 and "test_bad" not in out2 + err2
    report.check("mio-test-protocol", "PASS" if ok and ok2 else "FAIL", "native",
                 "" if ok and ok2 else "unexpected result: %s | %s" % (brief(text), brief(out2 + err2)))


    command = [sys.executable, ROOT / "tests/testrunner/parallel.py", "--mio", cli, "--bunko-root", ROOT / "bunko"]
    if platform.system() != "Windows" and not report.exec_prefix:
        command.append("--require-overlap")
    code, out, err, seconds = run(report, "mio-test-parallel", command)
    report.check("mio-test-parallel", "PASS" if code == 0 else "FAIL", "native", brief(err or out),
                 seconds=round(seconds, 1))


def test_packages():
    found = set()
    for top in ("bunko", "selfhost"):
        for path in (ROOT / top).rglob("*_test.mio"):
            found.add(path.parent.relative_to(ROOT).as_posix())
    return sorted(found)


def count(pattern, text):
    match = re.search(pattern, text)
    return int(match.group(1)) if match else 0


def native_test_jobs():
    raw = os.environ.get("MIO_TEST_JOBS", "").strip()
    if raw:
        try:
            return max(1, int(raw))
        except ValueError:
            pass
    return max(1, min(os.cpu_count() or 1, 4))


def batch_test_targets(all_packages, eligible_packages):
    """Partition eligible_packages into maximal recursive `<dir>/...` targets whose discovered
    packages are all eligible, falling back to single packages when a subtree contains an
    ineligible TARGET_ONLY_PACKAGES entry or only one eligible package."""
    eligible_set = set(eligible_packages)
    all_sorted = sorted(all_packages)
    batches = []

    def visit(prefix, candidates):
        eligible = [p for p in candidates if p in eligible_set]
        if not eligible:
            return
        if len(eligible) == len(candidates) and len(eligible) >= 2:
            batches.append((prefix + "/...", eligible))
            return
        if prefix in eligible_set:
            batches.append((prefix, [prefix]))
        children = {}
        head = prefix + "/"
        for pkg in candidates:
            if not pkg.startswith(head):
                continue
            rest = pkg[len(head):]
            child = head + rest.split("/", 1)[0]
            children.setdefault(child, []).append(pkg)
        for child in sorted(children):
            visit(child, children[child])

    roots = {}
    for pkg in all_sorted:
        top = pkg.split("/", 1)[0]
        roots.setdefault(top, []).append(pkg)
    for top in sorted(roots):
        visit(top, roots[top])
    return batches


def _json_package_failure_reason(entry, code, fallback):
    pkg_error = entry.get("error")
    if isinstance(pkg_error, dict) and (pkg_error.get("code") or pkg_error.get("message")):
        return "exit %s: %s %s" % (code, pkg_error.get("code", ""), pkg_error.get("message", ""))
    parts = []
    for test in entry.get("tests") or ():
        if test.get("status") not in ("failed", "compile_failed"):
            continue
        name = test.get("name", "<test>")
        err = test.get("error")
        failures = test.get("failures") or ()
        if isinstance(err, dict) and (err.get("code") or err.get("message")):
            parts.append("%s: %s %s" % (name, err.get("code", ""), err.get("message", "")))
        elif failures and isinstance(failures[0], dict):
            parts.append("%s: %s" % (name, failures[0].get("message") or failures[0].get("code", "")))
        else:
            parts.append("%s: %s" % (name, test.get("status")))
    if parts:
        return "exit %s: %s" % (code, brief("; ".join(parts)))
    return "exit %s: %s" % (code, brief(fallback))


def _record_mio_test_result(report, package, status, allow_skip, reason, seconds, passed, failed, skipped, failures):
    report.check("mio-test " + package, "PASS" if status == "PASS" else "FAIL" if status == "FAIL" else
                 ("SKIP" if allow_skip else "FAIL"), "native", reason,
                 required=status != "SKIP" or not allow_skip, seconds=round(seconds, 1),
                 passed=passed, failed=failed, skipped=skipped)
    if status == "SKIP" and allow_skip and passed > 0:
        report.check("mio-test " + package + " (non-skipped)", "PASS", "native", "", passed=passed)
    if status == "FAIL" or (status == "SKIP" and not allow_skip):
        failures.append(package)


def native_mio_test(report, cli, skips_allowed, target="", packages=None):
    """Every package with *_test.mio. A skipped test is never a pass: skips are reported separately (SKIP, with the
    test's own reason). Where every test must run (darwin-arm64, the primary target) a skip is a required failure."""
    failures = []
    explicit = packages is not None
    all_packages = list(packages) if explicit else test_packages()
    eligible = []
    for package in all_packages:
        only = TARGET_ONLY_PACKAGES.get(package)
        if only and target and target not in only:
            report.check("mio-test " + package, "NOT_RUN", "native",
                         "no native backend for this package on %s yet (runs on %s)" % (target, ", ".join(only)), required=False)
            continue
        eligible.append(package)

    jobs = native_test_jobs()
    batches = [(pkg, [pkg]) for pkg in eligible] if explicit or jobs <= 1 else batch_test_targets(all_packages, eligible)

    for target_arg, batch_packages in batches:
        if time.monotonic() - STARTED > BUDGET_SECONDS:
            for package in batch_packages:
                report.check("mio-test " + package, "NOT_RUN", "native",
                             "platform time budget (%ds) exhausted" % BUDGET_SECONDS)
                failures.append(package)
            continue

        if target_arg.endswith("/..."):
            label = "mio-test-batch-" + target_arg[:-4].replace("/", "_")
            command = [cli, "test", target_arg, f"-j={jobs}", "--format=json", "--lang", "en-US",
                       "--bunko-root", str(ROOT / "bunko")]
            code, out, err, seconds = run(report, label, command, timeout=max(900, 120 * len(batch_packages)))
            payload = None
            try:
                parsed = json.loads(out)
                if isinstance(parsed, dict) and isinstance(parsed.get("packages"), list):
                    payload = parsed
            except ValueError:
                payload = None
            if payload is None or code not in (0, 1):
                detail = "exit %s: %s" % (code, brief(err or out))
                for package in batch_packages:
                    _record_mio_test_result(report, package, "FAIL", skips_allowed and package != TCP_PACKAGE,
                                            detail, seconds / max(1, len(batch_packages)), 0, 0, 0, failures)
                continue
            by_path = {}
            for entry in payload["packages"]:
                if isinstance(entry, dict) and isinstance(entry.get("path"), str):
                    key = entry["path"].replace("\\", "/").lstrip("./")
                    by_path[key] = entry
            for package in batch_packages:
                allow_skip = skips_allowed and package != TCP_PACKAGE
                entry = by_path.get(package)
                if entry is None:
                    _record_mio_test_result(report, package, "FAIL", allow_skip,
                                            "package missing from batched mio test JSON output (exit %s): %s" % (code, brief(err or out)),
                                            0.0, 0, 0, 0, failures)
                    continue
                tests = entry.get("tests") or []
                passed = sum(1 for t in tests if t.get("status") == "passed")
                skipped = sum(1 for t in tests if t.get("status") == "skipped")
                failed = sum(1 for t in tests if t.get("status") in ("failed", "compile_failed"))
                reasons = sorted({t.get("skip_reason", "").strip() for t in tests
                                  if t.get("status") == "skipped" and t.get("skip_reason")})
                pkg_ms = sum(t.get("duration_ms", 0) for t in tests if isinstance(t.get("duration_ms"), (int, float)))
                pkg_seconds = pkg_ms / 1000.0
                pkg_status = entry.get("status", "")
                ok = pkg_status == "passed" and failed == 0 and (passed > 0 or skipped > 0)
                status = "PASS" if ok and passed > 0 and skipped == 0 else "FAIL" if not ok else "SKIP"
                reason = ("" if status == "PASS" else
                          _json_package_failure_reason(entry, code, err or out) if status == "FAIL" else
                          "%d skipped: %s" % (skipped, "; ".join(reasons)[:300]))
                _record_mio_test_result(report, package, status, allow_skip, reason,
                                        pkg_seconds, passed, failed, skipped, failures)
            continue

        package = batch_packages[0]
        label = "mio-test-" + package.replace("/", "_")
        allow_skip = skips_allowed and package != TCP_PACKAGE
        # This check parses the human-readable summary, so pin its language.
        command = [cli, "test", package, "--lang", "en-US"]
        if package == "bunko/kiso/thread":
            # Package-private tests compile the implementation under its canonical Bunko identity.
            command += ["--bunko-root", str(ROOT / "bunko")]
        code, out, err, seconds = run(report, label, command, timeout=900)
        text = out + err
        passed = count(r"Tests complete: (\d+) passed", text)
        failed = count(r"Tests complete: \d+ passed, (\d+) failed", text)
        skipped = count(r"Tests skipped: (\d+)", text)
        reasons = sorted({line.strip() for line in text.splitlines() if line.strip().startswith("skipped:")})
        complete = "Tests complete:" in text
        ok = code == 0 and complete and failed == 0 and (passed > 0 or skipped > 0)  # nothing executed is a failure
        status = "PASS" if ok and passed > 0 and skipped == 0 else "FAIL" if not ok else "SKIP"
        reason = ("" if status == "PASS" else
                  ("exit %s: %s" % (code, brief(text)) if status == "FAIL" else
                   "%d skipped: %s" % (skipped, "; ".join(reasons)[:300])))
        _record_mio_test_result(report, package, status, allow_skip, reason,
                                seconds, passed, failed, skipped, failures)
    return not failures


def reactor_checks(report, cli, target, work):
    """Run cancellation races, stress, a 1000-connection load test and EINTR on the Linux and Darwin reactor backends."""
    names = {"linux-amd64": "linux-reactor", "linux-arm64": "linux-arm64-reactor", "darwin-arm64": "darwin-reactor", "darwin-amd64": "darwin-amd64-reactor"}
    if target not in names:
        return report.check("reactor", "NOT_RUN", "native", "the reactor backend exists on linux-amd64, linux-arm64, darwin-arm64 and darwin-amd64 only (the primitives fail closed here)", required=False)
    name = names[target]
    output = Path(work) / "reactor-evidence"
    code, out, err, seconds = run(report, name, [sys.executable, ROOT / "tests/reactor/run.py", "--mio", str(cli), "--output", str(output)], timeout=1800)
    executed = "execution: NOT_RUN" not in out + err
    report.check(name, "PASS" if code == 0 and executed else "FAIL", "native",
                 "" if code == 0 and executed else "exit %s: %s" % (code, brief(err or out)), seconds=round(seconds, 1),
                 note="real %s over loopback sockets: repeated stress, --gc-stress, 1000-connection idle-efficiency load, EINTR" % ("kqueue" if target.startswith("darwin") else "epoll"))


def thread_checks(report, cli, target, work):
    """运行目标平台的原生线程套件。"""
    if target == "linux-amd64":
        code, out, err, seconds = run(report, "linux-thread-gc", [sys.executable, ROOT / "tests/threads/run.py", "--mio", str(cli)], timeout=3600)
        executed = "execution: NOT_RUN" not in out + err
        report.check("linux-thread-gc", "PASS" if code == 0 and executed else "FAIL", "native",
                     "" if code == 0 and executed else "exit %s: %s" % (code, brief(err or out)), seconds=round(seconds, 1),
                     note="real compiled multi-threaded programs, normal and --gc-stress, repeated; registration, stop-the-world, heap lock, join")
        code, out, err, seconds = run(report, "linux-channel-wake-benchmark", [sys.executable,
                ROOT / "tests/threads/bench_channel.py", "--mio", str(cli), "--output", report.logs / "channel-benchmark"], timeout=900)
        report.check("linux-channel-wake-benchmark", "PASS" if code == 0 else "NOT_RUN" if code == 2 else "FAIL", "native",
                     brief(out + err), required=False, seconds=round(seconds, 1))
        return
    if target == "linux-arm64":
        darwin_thread_core(report, cli, work / "core", target=target)
        darwin_thread_programs(report, cli, work / "programs", target=target)
        darwin_thread_faults(report, cli, work / "faults", target=target)
        return
    if target in ("darwin-amd64", "windows-amd64", "windows-arm64"):
        darwin_thread_core(report, cli, work / "core", target=target)
        darwin_thread_programs(report, cli, work / "programs", target=target)


def darwin_worker_baseline(report, cli, work):
    """Experimental baseline (not a parity claim): the Darwin/AArch64 M19ef worker bridge, built from source by the native CLI on this host.

    tests/m19ef/user-workers/builder.mio is compiled by the native CLI, then used to lower, link and ad-hoc sign real Mach-O images of the
    existing worker cases; each image is run repeatedly and its output must match exactly. This records what the internal bridge really does on
    hosted macOS ARM64 hardware. It is NOT the public thread API and never counts toward the parity matrix.
    """
    cases = [("ordinary", b"12000\n24000\n0\n"), ("capture", b"101\n102\n0\n"), ("deep", b"91\n0\n"), ("shapes", b"84\n84\n0\n"),
             ("remembered", b"0\n0\n"), ("join-long", b"3\n0\n0\n"), ("numeric", b"1.5\n3.25\nhai\niie\n7\n0\n"), ("many", b"3914700\nhai\n")]
    Path(work).mkdir(parents=True, exist_ok=True)
    builder = Path(work) / "worker-builder"
    ok, reason, _ = cli_build(report, "darwin-worker-builder", cli, "tests/m19ef/user-workers/builder.mio", "darwin-arm64", builder)
    if not ok:
        return report.check("darwin-worker-baseline", "FAIL", "native", "builder build failed: " + reason, required=False)
    failures, passed = [], []
    for case, expected in cases:
        image = Path(work) / (case + "-image")
        code, out, err, _ = run(report, "darwin-worker-build-" + case, [builder, ROOT, "tests/m19ef/user-workers/%s/main.mio" % case, ROOT / "bunko", image], timeout=600)
        if code != 0 or not image.is_file():
            failures.append("%s: image build exit %s: %s" % (case, code, brief(err or out)))
            continue
        os.chmod(image, 0o755)
        code, _, err, _ = run(report, "darwin-worker-sign-" + case, ["codesign", "--verify", "--strict", image])
        if code != 0:
            failures.append("%s: signature check exit %s: %s" % (case, code, brief(err)))
            continue
        for repeat in range(8):
            code, out, err, _ = run(report, "darwin-worker-run-%s-%d" % (case, repeat), [image], timeout=60)
            if code != 0 or out.encode() != expected:
                failures.append("%s run %d: exit %s stdout %r stderr %s" % (case, repeat, code, out[:120], brief(err, 120)))
                break
        else:
            passed.append(case)
    report.check("darwin-worker-baseline", "FAIL" if failures else "PASS", "native", "; ".join(failures)[:600], required=False,
                 passed=passed, note="experimental internal worker bridge only (16 slots): evidence for the audit, not parity")


def darwin_thread_core(report, cli, work, target="darwin-arm64"):
    """Run the public start/join witness."""
    prefix = "darwin" if target == "darwin-arm64" else target
    expected = b"hai\n7\n500500\n2001000\n4501500\n1400\n"
    Path(work).mkdir(parents=True, exist_ok=True)
    failures, passed = [], []
    for label, extra in (("normal", ()), ("gc-stress", ("--gc-stress",))):
        image = Path(work) / ("core-" + label + EXE.get(target, ""))
        ok, reason, _ = cli_build(report, f"{prefix}-thread-core-build-{label}", cli, "tests/threads/core_runtime.mio", target, image, extra=extra)
        if not ok:
            failures.append("%s: build failed: %s" % (label, reason))
            continue
        if target == "darwin-amd64" and label == "normal":
            code, out, err, _ = run(report, f"{prefix}-thread-linkage", ["otool", "-L", image], timeout=30)
            deps = [line.split()[0] for line in out.splitlines()[1:] if line.strip()]
            linked = code == 0 and deps == ["/usr/lib/libSystem.B.dylib"]
            report.check(f"{prefix}-thread-linkage", "PASS" if linked else "FAIL", "native", "" if linked else brief(err or out))
        for repeat in range(10):
            code, out, err, _ = run(report, f"{prefix}-thread-core-run-{label}-{repeat}", [image], timeout=60)
            if code != 0 or out.encode() != expected:
                failures.append("%s run %d: exit %s stdout %r stderr %s" % (label, repeat, code, out[:160], brief(err, 160)))
                break
        else:
            passed.append(label)
    report.check(f"{prefix}-thread-core", "FAIL" if failures else "PASS", "native", "; ".join(failures)[:700], passed=passed,
                 note="repeated start and join, normal and gc-stress")


def darwin_thread_programs(report, cli, work, target="darwin-arm64"):
    """Build and run thread and channel programs with shared output expectations."""
    prefix = "darwin" if target == "darwin-arm64" else target
    import importlib.util
    spec = importlib.util.spec_from_file_location("threads_run", ROOT / "tests/threads/run.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    names = ["basic", "captures", "nested", "many", "channel_basic", "channel_close", "channel_forward", "channel_graphs", "channel_mpmc", "summary_copy",
             "gc_stress", "gc_lifecycle", "channel_races", "channel_lifecycle", "invalid_handles", "concurrent_join", "creation_limit", "lifecycle_cycles",
             "shutdown_active", "epoch_retention", "heap_invariants", "alloc_lock", "alloc_lock_stress", "alloc_lock_wait"]
    stress = ["basic", "nested", "channel_basic", "channel_close", "channel_forward", "concurrent_join", "epoch_retention", "heap_invariants", "alloc_lock_stress"]
    aarch64_cases = {
        "channel_exhaustion": b"channel exhaustion: ok\n",
        "array_bulk_safepoint": b"1230159\n200010000\n",
    }
    if target not in ("darwin-amd64", "windows-amd64"):
        # The exhaustion fixture assumes the AArch64 runtime's fixed control-block pool.
        names.append("channel_exhaustion")
    names.extend(("channel_concurrent_alloc", "array_bulk_safepoint"))
    stress.extend(("channel_concurrent_alloc", "array_bulk_safepoint"))
    if target in ("darwin-amd64", "windows-amd64"):
        names.extend(("stack_reuse", "control_word_limits"))
        stress.extend(("many", "channel_mpmc", "lifecycle_cycles", "stack_reuse"))
    if target == "windows-amd64":
        stress.append("alloc_lock")
    expected = {**module.PROGRAMS, **aarch64_cases}
    Path(work).mkdir(parents=True, exist_ok=True)
    failures, passed = [], []
    jobs = []
    for name in names:
        for label, extra in (("normal", ()), ("gc-stress", ("--gc-stress",))):
            if label == "gc-stress" and name not in stress:
                continue
            jobs.append((name, label, extra, Path(work) / ("%s-%s%s" % (name, label, EXE.get(target, "")))))

    def build_one(job):
        name, label, extra, image = job
        ok, reason, _ = cli_build(report, f"{prefix}-thread-programs-build-{name}-{label}", cli,
                                  str(ROOT / "tests/threads" / (name + ".mio")), target, image, extra=extra)
        return name, label, image, ok, reason

    # 各次 mio build 互不依赖，编译阶段可并行；运行阶段串行以免 creation_limit 等时序用例误报。
    for name, label, image, ok, reason in parallel_map(build_one, jobs):
        if not ok:
            failures.append("%s/%s: build failed: %s" % (name, label, brief(reason, 160)))
            continue
        repeats = 3 if label == "normal" else 1
        if name == "creation_limit":
            repeats = 5   # every run is recorded: a timing-dependent failure shows as a rate instead of the first failure
        bad = []
        for repeat in range(repeats):
            run_label = f"{prefix}-thread-programs-run-{name}-{label}-{repeat}"
            run_timeout = 180
            if target == "windows-amd64":
                run_timeout = 60
            if target == "windows-arm64" and label == "gc-stress":
                run_timeout = 300
            if target == "darwin-arm64":
                code, out, err, seconds = run_sampled(report, run_label, [image], timeout=run_timeout, sample_after=20)
            else:
                code, out, err, seconds = run(report, run_label, [image], timeout=run_timeout)
            if code != 0 or out.encode() != expected[name]:
                bad.append("run %d: exit %s after %.1fs stdout %r stderr %s" % (repeat, code, seconds or 0, out[:80], brief(err, 80)))
                if name != "creation_limit":
                    break
        if bad:
            failures.append("%s/%s: %d of %d runs failed (%s)" % (name, label, len(bad), repeats, "; ".join(bad)[:400]))
        else:
            passed.append("%s/%s" % (name, label))
    report.check(f"{prefix}-thread-programs", "FAIL" if failures else "PASS", "native", "; ".join(failures)[:900], passed=passed)


def darwin_thread_epochs(report, cli, work):
    """Evidence for the heap-exclusion classification (non-required until it has a CI history).
    Static half: tests/threads/heap_epochs.py cross-builds tests/threads/heap_epochs.mio for darwin-arm64 and counts the heap-entering call sites per
    function of the emitted image. Run-time half: the same program built natively, normal and --gc-stress, run on this host, output compared."""
    code, out, err, seconds = run(report, "darwin-thread-epochs-static", [sys.executable, ROOT / "tests/threads/heap_epochs.py", "--mio", str(cli)], timeout=300)
    problems = [] if code == 0 else ["static: " + brief((out + err).replace("\n", " | "), 300)]
    Path(work).mkdir(parents=True, exist_ok=True)
    expected = b"hai\nhai\nhai\nhai\n4266394162\n"
    for label, extra in (("normal", ()), ("gc-stress", ("--gc-stress",))):
        image = Path(work) / ("heap-epochs-" + label)
        ok, reason, _ = cli_build(report, "darwin-thread-epochs-build-" + label, cli, str(ROOT / "tests/threads/heap_epochs.mio"), "darwin-arm64", image, extra=extra)
        if not ok:
            problems.append("%s: build failed: %s" % (label, brief(reason, 160)))
            continue
        for repeat in range(3):
            code, out, err, seconds = run_sampled(report, "darwin-thread-epochs-run-%s-%d" % (label, repeat), [image], timeout=180, sample_after=60)
            if code != 0 or out.encode() != expected:
                problems.append("%s run %d: exit %s after %.1fs stdout %r stderr %s" % (label, repeat, code, seconds or 0, out[:80], brief(err, 80)))
                break
    report.check("darwin-thread-epochs", "FAIL" if problems else "PASS", "native", "; ".join(problems)[:900], required=False)


def darwin_thread_probe(report, cli, work):
    """Diagnostic (non-required): tests/threads/limit_probe.mio output, exit status and time are recorded as evidence, never compared."""
    Path(work).mkdir(parents=True, exist_ok=True)
    image = Path(work) / "limit-probe"
    ok, reason, _ = cli_build(report, "darwin-thread-probe-build", cli, str(ROOT / "tests/threads/limit_probe.mio"), "darwin-arm64", image)
    if not ok:
        return report.check("darwin-thread-probe", "FAIL", "native", brief(reason, 300), required=False)
    code, out, err, seconds = run(report, "darwin-thread-probe-run", [image], timeout=120)
    report.check("darwin-thread-probe", "PASS" if code == 0 else "FAIL", "native", "exit %s after %.1fs stdout %s stderr %s" % (code, seconds or 0, out.replace("\n", ",")[:600], brief(err, 200)), required=False)


def darwin_thread_bench(report, cli, work):
    """Evidence only (non-required): benchmarks/threads/efficiency.mio built for darwin-arm64 and run on this host; the lines it prints
    (name,milliseconds,operations) and the exit status are recorded. PASS requires a successful exit and every expected phase's work count;
    partial output from a timeout remains evidence, but cannot be reported as a successful benchmark."""
    Path(work).mkdir(parents=True, exist_ok=True)
    image = Path(work) / "efficiency"
    ok, reason, _ = cli_build(report, "darwin-thread-bench-build", cli, str(ROOT / "benchmarks/threads/efficiency.mio"), "darwin-arm64", image)
    if not ok:
        return report.check("darwin-thread-bench", "FAIL", "native", brief(reason, 300), required=False)
    lines, complete = [], True
    expected = {"start_join": 20000, "fan_join": 6400, "pingpong": 20000, "mpmc": 400000,
                "alloc_1": 2000000, "alloc_2": 4000000, "alloc_4": 8000000}
    for repeat in range(2):
        code, out, err, seconds = run_sampled(report, "darwin-thread-bench-run-%d" % repeat, [image], timeout=240, sample_after=45 if repeat == 0 else 100000)
        try:
            rows = [line.split(",") for line in out.splitlines()]
            measurements = {name: (int(ms), int(operations)) for name, ms, operations in rows}
            good = (code == 0 and len(rows) == len(expected) and measurements.keys() == expected.keys()
                    and all(ms >= 0 and operations == expected[name] for name, (ms, operations) in measurements.items()))
        except ValueError:
            good = False
        complete = complete and good
        lines.append("run %d: exit %s after %.1fs %s" % (repeat, code, seconds or 0, out.strip().replace("\n", " ")[:400]))
    report.check("darwin-thread-bench", "PASS" if complete else "FAIL", "native", " | ".join(lines)[:1500], required=False)


# Baseline of the phase comparison: the last natively measured head (ebff537: bounded epoch retention, observation build, spin 128). The candidate adds the
# allocation lock (docs/darwin-thread-heap-exclusion-design.md section 11), so baseline and candidate thread images differ and the comparison is the A/B of
# that change; the A/A noise floor of the comparison was measured earlier (c7bece5 against 868068c, byte-identical images).
BASELINE_SHA = "ebff537c86f0b669794000ddcabd45e3cab92b1f"


def resolve_git_root(start=ROOT):
    """Locate the git repository root even when ROOT is a disposable non-git checkout."""
    for candidate in (Path(start), Path.cwd()):
        if not candidate.exists():
            continue
        proc = subprocess.run(["git", "-C", str(candidate), "rev-parse", "--show-toplevel"],
                              capture_output=True, text=True)
        if proc.returncode == 0 and proc.stdout.strip():
            return Path(proc.stdout.strip()).resolve()
    return None


def prepare_darwin_baseline(report, cli, work, baseline_sha=BASELINE_SHA, repo_root=None):
    """Materialize, verify, and build the immutable historical baseline CLI.

    Returns dict(ok=bool, status=str, cli=Path|None, reason=str, baseline_sha=str,
                 archive_sha256=str, cli_sha256=str).
    Never silently falls back to candidate-only benchmarking.
    """
    import tarfile
    result = dict(ok=False, status="BASELINE_NOT_AVAILABLE", cli=None, reason="",
                  baseline_sha=baseline_sha, archive_sha256="", cli_sha256="")
    if not cli or not Path(cli).is_file():
        result["reason"] = f"missing compiler executable: {cli}"
        return result
    root = Path(repo_root).resolve() if repo_root else resolve_git_root(ROOT)
    if root is None or not (root / ".git").exists():
        result["reason"] = "cannot resolve git repository root for baseline archive"
        return result

    base_dir = Path(work) / "baseline-src"
    archive_path = Path(work) / "baseline-src.tar"
    base_cli = Path(work) / "mio-baseline"
    shutil.rmtree(base_dir, ignore_errors=True)
    archive_path.unlink(missing_ok=True)
    base_cli.unlink(missing_ok=True)
    base_dir.mkdir(parents=True)

    code, out, err, _ = run(report, "darwin-thread-phases-baseline-fetch",
                            ["git", "-C", str(root), "fetch", "--depth=1", "origin", baseline_sha],
                            cwd=root, timeout=300)
    if code != 0:
        result["reason"] = f"baseline fetch failed (exit {code}): {brief(err or out)}"
        return result

    code, rev_out, rev_err, _ = run(report, "darwin-thread-phases-baseline-rev",
                                    ["git", "-C", str(root), "rev-parse", "--verify", f"{baseline_sha}^{{commit}}"],
                                    cwd=root, timeout=60)
    resolved_sha = rev_out.strip()
    if code != 0 or resolved_sha != baseline_sha:
        result["reason"] = f"baseline SHA mismatch: expected {baseline_sha}, got {resolved_sha or brief(rev_err)}"
        return result

    code, out, err, _ = run(report, "darwin-thread-phases-baseline-archive",
                            ["git", "-C", str(root), "archive", "--format=tar", "--output", str(archive_path), baseline_sha],
                            cwd=root, timeout=300)
    if code != 0 or not archive_path.is_file():
        result["reason"] = f"baseline git archive failed (exit {code}): {brief(err or out)}"
        return result

    result["archive_sha256"] = sha256(archive_path)
    try:
        with tarfile.open(archive_path, "r:") as tf:
            tf.extractall(base_dir)
    except (OSError, tarfile.TarError) as error:
        result["reason"] = f"corrupt baseline source archive: {error}"
        return result

    required_paths = (base_dir / "bunko" / "kiso", base_dir / "selfhost" / "cli" / "main.mio")
    missing = [str(p.relative_to(base_dir)) for p in required_paths if not p.exists()]
    if missing:
        result["reason"] = f"baseline tree missing required sources: {', '.join(missing)}"
        return result

    ok, reason, _ = cli_build(report, "darwin-thread-phases-baseline-build", cli, "selfhost/cli",
                              "darwin-arm64", base_cli, extra=("--bunko-root", str(base_dir / "bunko")), cwd=base_dir)
    if not ok or not base_cli.is_file():
        result["reason"] = f"baseline compilation failed: {reason}"
        return result

    result["ok"] = True
    result["status"] = "PASS"
    result["cli"] = base_cli
    result["cli_sha256"] = sha256(base_cli)
    return result


def phase_comparison(path, phases, repeat, code):
    lines = []
    incomplete = {"candidate": [], "baseline": []}
    try:
        data = json.loads(path.read_text())
        for phase in phases:
            entry = data["phases"][phase]
            for label in incomplete:
                contender = entry["contenders"][label]
                status = contender["status"]
                runs = contender.get("runs") or []
                timeouts = sum(r["timed_out"] for r in runs)
                completed = [r["wall_s"] for r in runs if r["status"] == "COMPLETE" and not r["timed_out"]]
                if phase != "mpmc_probe" and (status != "COMPLETE" or len(completed) != repeat or len(runs) != repeat):
                    incomplete[label].append(phase)
                lines.append(f"{phase}/{label}={status} completed wall(s) {completed}, "
                             f"{timeouts} censored at {entry['budget_s']}s")
        comparison = "COMPLETE" if code == 0 and not any(incomplete.values()) else "INCOMPLETE"
        evidence = dict(comparison=comparison, incomplete_phases=incomplete)
        detail = " | ".join([comparison] + [
            f"{label}: incomplete {', '.join(missing)}" if missing else f"{label}: complete"
            for label, missing in incomplete.items()
        ] + lines)
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as problem:
        comparison = "INCOMPLETE"
        evidence = dict(comparison=comparison)
        detail = f"invalid or incomplete benchmark report: {problem}"
    return comparison, detail, evidence


def darwin_thread_phases(report, cli, work):
    """Evidence only (non-required): every benchmark phase of benchmarks/threads/efficiency.mio built and run as its own process with its own budget
    (scripts/ci/thread_bench.py), plus the 10 s mpmc_probe that reports per-worker counts. Unlike darwin-thread-bench, an unfinished mpmc cannot hide
    start_join, fan_join, pingpong or the alloc_* phases. PASS only if every benchmark phase is COMPLETE (probe excluded) and the baseline materialized."""
    import json
    Path(work).mkdir(parents=True, exist_ok=True)
    # Weak scaling alloc_1/2/4 (2000000 iterations per thread), strong scaling alloc_s1/alloc_s4 (4000000 in total; alloc_2 is the 2-thread point),
    # the original mpmc_long reproducer (unchanged program, 120 s watchdog) and the bounded probe. Everything lands under logs/ so the CI upload keeps
    # reports, raw stdout/stderr of every run (failed and timed-out ones too), samples and symbol maps.
    phases = ["start_join", "fan_join", "pingpong", "alloc_1", "alloc_2", "alloc_4", "alloc_s1", "alloc_s4", "mpmc_probe", "mpmc_long"]
    phases_dir = report.logs / "thread-phases"
    repeat = 4
    argv = [sys.executable, ROOT / "scripts/ci/thread_bench.py", "--mio", str(cli), "--target", "darwin-arm64", "--repeat", str(repeat), "--budget", "120",
            "--sample-after", "25", "--symbols", "--output", str(phases_dir)]
    baseline = prepare_darwin_baseline(report, cli, work, BASELINE_SHA)
    report.check("darwin-thread-phases-baseline", "PASS" if baseline["ok"] else "FAIL", "native",
                 baseline["reason"] if not baseline["ok"] else f"sha={baseline['baseline_sha'][:12]} archive={baseline['archive_sha256'][:12]}",
                 required=False, baseline_status=baseline["status"], baseline_sha=baseline["baseline_sha"],
                 archive_sha256=baseline["archive_sha256"], baseline_cli_sha256=baseline["cli_sha256"])
    if not baseline["ok"]:
        report.check("darwin-thread-phases", "FAIL", "native",
                     f"{baseline['status']}: {baseline['reason']}", required=False,
                     baseline_status=baseline["status"], incomplete_evidence=True)
        darwin_thread_start_repeat(report, cli, Path(work) / "start-repeat", None)
        darwin_pthread_burst(report, Path(work) / "pthread-burst")
        return
    base_cli = baseline["cli"]
    argv += ["--baseline-mio", str(base_cli)]
    for phase in phases:
        argv += ["--phase", phase]
    code, out, err, seconds = run(report, "darwin-thread-phases-run", argv, timeout=6600)
    comparison, detail, evidence = phase_comparison(phases_dir / "report.json", phases, repeat, code)
    report.check("darwin-thread-phases", "PASS" if comparison == "COMPLETE" else "FAIL",
                 "native", detail[:9000], required=False, **evidence)
    darwin_thread_start_repeat(report, cli, Path(work) / "start-repeat", base_cli)
    darwin_pthread_burst(report, Path(work) / "pthread-burst")


def darwin_thread_start_repeat(report, cli, work, baseline_cli=None):
    """Evidence only (non-required): thread creation and join, repeated, candidate against the baseline compiler on the same runner in the same job.
    A start_join/candidate sample once ended with status 41 (a failed thread_open_shared: the OS refused a thread resource) in 1 of 86 Darwin samples
    over 24 runs, never reproduced; the thread start/join code is token-identical to the base, so this check does not assert a cause. It measures how often
    start_join and fan_join fail on this runner (scripts/ci/thread_bench.py decodes the status and records the kernel limits after every failed run) so
    the failure rate is known per head and a baseline failing the same way is visible. PASS only if every sample of every contender is COMPLETE; any
    failed sample is FAIL with its decoded status, never retried and never dropped. The raw output of every sample lands under logs/thread-start-repeat."""
    import json
    Path(work).mkdir(parents=True, exist_ok=True)
    output = report.logs / "thread-start-repeat"
    argv = [sys.executable, ROOT / "scripts/ci/thread_bench.py", "--mio", str(cli), "--target", "darwin-arm64", "--repeat", "40", "--budget", "120",
            "--phase", "start_join", "--phase", "fan_join", "--output", str(output)]
    if baseline_cli is not None and Path(baseline_cli).is_file():
        argv += ["--baseline-mio", str(baseline_cli)]
    code, out, err, seconds = run(report, "darwin-thread-start-repeat-run", argv, timeout=1800)
    lines, failures, samples = [], [], 0
    try:
        data = json.loads((output / "report.json").read_text())
        for phase, entry in data["phases"].items():
            for label, contender in entry["contenders"].items():
                runs = contender.get("runs") or []
                samples += len(runs)
                bad = [(index, run_["reason"]) for index, run_ in enumerate(runs) if run_.get("status") != "COMPLETE"]
                failures += ["%s/%s sample %d: %s" % (phase, label[:4], index, reason) for index, reason in bad]
                lines.append("%s/%s %d/%d COMPLETE" % (phase, label[:4], len(runs) - len(bad), len(runs)))
    except (OSError, ValueError, KeyError) as problem:
        report.check("darwin-thread-start-repeat", "FAIL", "native", "no report: %s (exit %s) | %s" % (problem, code, brief(out + err, 300)), required=False)
        return
    ok = code == 0 and samples > 0 and not failures
    report.check("darwin-thread-start-repeat", "PASS" if ok else "FAIL", "native",
                 (("exit %s; " % code if code != 0 else "") + "; ".join(failures) + " | " if failures or code != 0 else "") + " ".join(lines), required=False)


def darwin_pthread_burst(report, work, repeat=40, threads=20000):
    """Evidence only (non-required): is a refused thread creation an OS limit rather than a Mio defect? tests/threads/pthread_burst.c creates and joins
    `threads` threads back to back with the worker's 8 MiB stack attribute and no Mio code, `repeat` times on this runner. PASS: every thread of every
    run was created and joined. FAIL: the OS refused pthread_create without Mio involved (the reason gives the errno and the iteration), or a run
    failed otherwise. NOT_RUN: no C compiler. A refusal is never retried; the counts are the evidence, next to darwin-thread-start-repeat."""
    import errno as errno_names
    Path(work).mkdir(parents=True, exist_ok=True)
    binary = Path(work) / "pthread-burst"
    code, out, err, _ = run(report, "darwin-pthread-burst-build", ["clang", "-O2", "-Wall", "-Wextra", "-Werror", "-std=c11", ROOT / "tests/threads/pthread_burst.c", "-o", binary], timeout=300)
    if code != 0 or not binary.is_file():
        report.check("darwin-pthread-burst", "NOT_RUN", "native", "the C witness did not build (exit %s): %s" % (code, brief(out + err, 200)), required=False)
        return
    refused, created, problems, first = 0, 0, [], None
    for index in range(repeat):
        code, out, err, _ = run(report, "darwin-pthread-burst-run-%d" % index, [binary, str(threads)], timeout=300)
        found = re.search(r"created=(\d+) refused=(\d+) first_refused_at=(-?\d+) first_errno=(\d+)", out)
        if not found:
            problems.append("run %d: exit %s without a result line" % (index, code))
            continue
        created += int(found.group(1))
        refused += int(found.group(2))
        if int(found.group(2)) and first is None:
            first = "run %d refused thread %s with errno %s (%s)" % (index, found.group(3), found.group(4), errno_names.errorcode.get(int(found.group(4)), "unknown"))
        if code != (1 if int(found.group(2)) else 0):
            problems.append("run %d: exit %s" % (index, code))
    detail = "%d runs x %d threads: %d created, %d refused" % (repeat, threads, created, refused)
    if first:
        detail = first + "; " + detail + " (the OS refused pthread_create without any Mio code)"
    if problems:
        detail = "; ".join(problems[:3]) + " | " + detail
    report.check("darwin-pthread-burst", "PASS" if not refused and not problems else "FAIL", "native", detail, required=False)


def darwin_thread_observe(report, cli, work):
    """Evidence only (non-required, INSTRUMENTED runs, never used for timing): the thread phases built with --observe, once with and once without
    bounded epoch retention (same compiler, MIO_OBSERVE_NO_RETENTION=1). The images print the epochs entered, the wait distributions of the epoch
    protocol calls (heap enter, poll/park, block leave), the heap observation record (collections, pause histogram, live/peak bytes) and the driver adds
    per-run peak RSS and context switches. Reports and raw stderr land under logs/thread-observe (uploaded). PASS only if every run completed and printed counters."""
    import json
    Path(work).mkdir(parents=True, exist_ok=True)
    out_dir = report.logs / "thread-observe"
    argv = [sys.executable, ROOT / "scripts/ci/thread_bench.py", "--mio", str(cli), "--target", "darwin-arm64", "--observe", "--repeat", "1", "--budget", "120",
            "--output", str(out_dir)]
    phases = ("alloc_1", "alloc_2", "pingpong", "mpmc_probe")
    for phase in phases:
        argv += ["--phase", phase]
    code, out, err, seconds = run(report, "darwin-thread-observe-run", argv, timeout=2400)
    complete = code == 0
    lines = [] if complete else [f"benchmark exit {code}"]
    try:
        data = json.loads((out_dir / "report.json").read_text())
        for phase in phases:
            for label in ("observed", "observed-noretention"):
                contender = data["phases"][phase]["contenders"][label]
                runs = contender.get("runs", [])
                if len(runs) != 1:
                    complete = False
                    lines.append(f"{phase}/{label}: expected one observed run, got {len(runs)}")
                    continue
                r = runs[0]
                obs = r.get("observation") or {}
                complete &= contender["status"] == r["status"] == "COMPLETE" and not r.get("timed_out") and bool(obs)
                he = (r.get("waits") or {}).get("heap_enter", {})
                lines.append("%s/%s=%s epochs=%s heap_enter p95<=%s mean_ns=%s gc=%s rss_mb=%s vcsw=%s" % (
                    phase, label, r["status"], obs.get("thread.epochs_entered"), he.get("p95_bucket_upper"), he.get("mean_ns"),
                    obs.get("gc.gc_count"), round(r.get("maxrss_bytes", 0) / 1048576), r.get("voluntary_csw")))
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as problem:
        complete = False
        lines.append(f"incomplete report: {problem}")
    report.check("darwin-thread-observe", "PASS" if complete else "FAIL", "native", " | ".join(lines)[:9000], required=False)


def darwin_dylib(report, cli, *, full=True):
    name = "darwin-dylib" if full else "darwin-dylib-core"
    output = report.logs / ("dylib" if full else "dylib-core")
    flags = ["--embedded-bunko"] if full else []
    code, out, err, _ = run(
        report, f"{name}-run",
        [sys.executable, ROOT / "tests/ffi/dylib/run.py", "--mio", cli, "--output", output, *flags],
        timeout=600,
    )
    report.check(name, "PASS" if code == 0 else "FAIL", "native", brief(out + err, 300))

def darwin_c_abi(report, cli, work):
    """Darwin ARM64 C ABI acceptance (docs/darwin-arm64-c-ffi.md), non-required until it has a CI history. tests/ffi/darwin-arm64/run.py builds Clang
    objects, an archive and a dylib, links them into signed Mio programs with the compiler built from this source, runs them, and checks the rejections
    and the other targets' diagnostics. The module is registered for the deferred `Native Verification / macos-arm64` job only, so without this check the
    pull-request Native run executed no C ABI test at all. The driver exits 0 when something passed even if other checks were SKIP or NOT_RUN, so PASS here
    additionally requires a report with no FAIL and no NOT_RUN; the single SKIP the driver reports without `--baseline` (ordinary-binary-identity) is
    named in the reason and never counted as a pass. The raw log of every command lands under logs/c-abi."""
    import json
    Path(work).mkdir(parents=True, exist_ok=True)
    shared = report.logs / "shared-c-fixtures"
    code, out, err, _ = run(report, "darwin-shared-native-fixtures", [sys.executable, ROOT / "native-tests/darwin.py", "--mio", cli, "--output", shared], timeout=1800)
    status, detail = "FAIL", brief(err or out)
    try:
        checks = json.loads((shared / "report.json").read_text(encoding="utf-8"))["checks"]
        needed = {"Mio dylib calls normal", "Mio dylib calls gc-stress"}
        passed = {c["name"] for c in checks if c["status"] == "PASS"}
        failures = [c for c in checks if c["status"] != "PASS" and c["name"] != "Darwin runtime token loader"]
        status = "PASS" if code == 0 and needed <= passed and not failures else "FAIL"
        detail = "; ".join(c["name"] + ":" + c["status"] for c in failures)
    except (OSError, ValueError, KeyError):
        pass
    report.check("darwin-shared-native-fixtures", status, "native", detail)
    output = report.logs / "c-abi"
    code, out, err, seconds = run(report, "darwin-c-abi-run", [sys.executable, ROOT / "tests/ffi/darwin-arm64/run.py", "--mio", str(cli), "--output", str(output)], timeout=1800)
    try:
        checks = json.loads((output / "report.json").read_text(encoding="utf-8"))["checks"]
    except (OSError, ValueError, KeyError) as problem:
        report.check("darwin-c-abi", "FAIL", "native", "no report: %s (exit %s) | %s" % (problem, code, brief(out + err, 300)), required=False)
        return
    count = lambda status: [item["name"] for item in checks if item.get("status") == status]
    passed, failed, not_run, skipped = count("PASS"), count("FAIL"), count("NOT_RUN"), count("SKIP")
    unexpected_skips = [name for name in skipped if name != "ordinary-binary-identity"]
    problems = []
    if code != 0:
        problems.append("exit %s" % code)
    if failed:
        problems.append("FAIL: %s" % ", ".join(failed))
    if not_run:
        problems.append("NOT_RUN: %s" % ", ".join(not_run))
    if unexpected_skips:
        problems.append("SKIP: %s" % ", ".join(unexpected_skips))
    if not passed:
        problems.append("no check passed")
    detail = "%d PASS, %d FAIL, %d NOT_RUN, %d SKIP%s" % (len(passed), len(failed), len(not_run), len(skipped),
                                                          " (%s, no baseline compiler supplied)" % ", ".join(skipped) if skipped and not unexpected_skips else "")
    report.check("darwin-c-abi", "FAIL" if problems else "PASS", "native", ("; ".join(problems) + " | " if problems else "") + detail, required=False)


def linux_shared(report, cli, work):
    """Required Linux x86-64 shared-library generation check (docs/linux-amd64-shared-libraries.md).
    tests/shared/linux-amd64/run.py builds four independent libraries and one aggregate from real Mio modules with the compiler built from this
    source (`mio build --shared`), inspects every file with readelf/nm/objdump/ldd, loads them from a real C host (dlopen, dlsym, calls, dlclose,
    several libraries at once, a collector stress), runs the negative checks and compares the static executables with the base compiler when one is
    supplied. The same libraries are also linked by the Mio native linker (`--linker native`, kiso/aot/elfdyn) with only trap programs on PATH,
    inspected and loaded by the same C host. PASS requires no FAIL; NOT_RUN is limited to tools the host may lack (file, valgrind, strace; the
    trap-program check covers linker execution without strace) and the optional base-compiler comparison, and is named in the detail. Raw logs
    land under logs/linux-shared."""
    import json
    Path(work).mkdir(parents=True, exist_ok=True)
    output = report.logs / "linux-shared"
    code, out, err, seconds = run(report, "linux-shared-run", [sys.executable, ROOT / "tests/shared/linux-amd64/run.py", "--mio", str(cli), "--output", str(output)], timeout=1800)
    try:
        checks = json.loads((output / "report.json").read_text(encoding="utf-8"))["checks"]
    except (OSError, ValueError, KeyError) as problem:
        report.check("linux-shared", "FAIL", "native", "no report: %s (exit %s) | %s" % (problem, code, brief(out + err, 300)))
        return
    count = lambda status: [item["name"] for item in checks if item.get("status") == status]
    passed, failed, not_run = count("PASS"), count("FAIL"), count("NOT_RUN")
    allowed = ("file(1) reports", "valgrind", "strace execve trace", "byte-identical to the base commit")
    unexpected = [name for name in not_run if not any(item in name for item in allowed)]
    problems = []
    if code != 0:
        problems.append("exit %s" % code)
    if failed:
        problems.append("FAIL: %s" % ", ".join(failed))
    if unexpected:
        problems.append("NOT_RUN: %s" % ", ".join(unexpected))
    if not passed:
        problems.append("no check passed")
    detail = "%d PASS, %d FAIL, %d NOT_RUN%s" % (len(passed), len(failed), len(not_run), " (tools absent: %s)" % ", ".join(not_run) if not_run and not unexpected else "")
    report.check("linux-shared", "FAIL" if problems else "PASS", "native", ("; ".join(problems) + " | " if problems else "") + detail)


def linux_dynamic_libraries(report, cli, work):
    """Linux AMD64 shared-library loading through the production Bunko package kiso/ffi/linux (docs/linux-dynamic-libraries.md). Required: it
    has passed on every Linux AMD64 native run since the loader landed, and it is the only native test of several kiso/ffi/linux wrappers
    (scripts/ci/bunko_matrix_coverage.json). tests/ffi/linux-amd64-dynamic/run.py builds the six native modules (math, buffer, state, zlib, SQLite, OpenSSL) and a dependency pair with `cc -fPIC -shared`, inspects them with readelf/nm/ldd,
    compiles the Mio end-to-end cases with the compiler built from this source (also with --gc-stress), runs them, and checks the static and dynamic ELF layouts
    and the benchmark. It needs the zlib, SQLite3 and OpenSSL development packages; without them the module build fails and this check FAILs (never skips).
    Raw logs, report.json and bench.txt land under logs/linux-dynamic-libraries."""
    import json
    Path(work).mkdir(parents=True, exist_ok=True)
    output = report.logs / "linux-dynamic-libraries"
    code, out, err, seconds = run(report, "linux-dynamic-libraries-run", [sys.executable, ROOT / "tests/ffi/linux-amd64-dynamic/run.py", "--mio", str(cli), "--output", str(output), "--bench"], timeout=3600)
    try:
        results = json.loads((output / "report.json").read_text(encoding="utf-8"))["results"]
    except (OSError, ValueError, KeyError) as problem:
        report.check("linux-dynamic-libraries", "FAIL", "native", "no report: %s (exit %s) | %s" % (problem, code, brief(out + err, 300)))
        return
    failed = [item["name"] for item in results if item.get("status") != "PASS"]
    passed = [item["name"] for item in results if item.get("status") == "PASS"]
    problems = []
    if code != 0:
        problems.append("exit %s" % code)
    if failed:
        problems.append("FAIL: %s" % ", ".join(failed))
    if not passed:
        problems.append("no check passed")
    report.check("linux-dynamic-libraries", "FAIL" if problems else "PASS", "native", ("; ".join(problems) + " | " if problems else "") + "%d PASS, %d FAIL" % (len(passed), len(failed)))


def gpu_c_abi(report, cli, work):
    work.mkdir(parents=True, exist_ok=True)
    native = ROOT / "bunko/kiso/gpu/native"
    obj = work / "gpu.o"
    image = work / "gpu-guards"
    if report.target == "darwin-arm64":
        compile_args = ["xcrun", "--sdk", "macosx", "clang", "-arch", "arm64", "-fobjc-arc",
                        "-O2", "-Wall", "-Wextra", "-I", native / "include", "-c", native / "metal/mio_gpu_metal.m", "-o", obj]
        linker_args = ["-framework", "Metal", "-framework", "Foundation"]
    else:
        compile_args = ["gcc", "-std=c11", "-O2", "-Wall", "-Wextra", "-Werror", "-fPIC",
                        "-I", native / "include", "-c", native / "cuda/mio_gpu_cuda.c", "-o", obj]
        linker_args = ["-ldl"]

    code, out, err, _ = run(report, "gpu-c-abi-object", compile_args)
    if code != 0:
        report.check("gpu-c-abi-guards", "FAIL", "native", brief(err or out))
        return
    ok, reason, _ = cli_build(report, "gpu-c-abi-build", cli, ROOT / "tests/ffi/gpu/guards.mio",
                              report.target, image, extra=("--link", obj, *linker_args))
    if not ok:
        report.check("gpu-c-abi-guards", "FAIL", "native", reason)
        return
    code, out, err, _ = run(report, "gpu-c-abi-run", [image])
    ok = code == 0 and out == "gpu C ABI guards: ok\n"
    report.check("gpu-c-abi-guards", "PASS" if ok else "FAIL", "native", "" if ok else brief(err or out))


def linux_c_abi(report, cli, work):
    """Linux x86-64 (System V AMD64) C ABI acceptance (docs/linux-amd64-c-ffi.md), non-required until it has a CI history. tests/ffi/linux-amd64/run.py
    compiles real C fixtures with the host GCC (and Clang when installed) into objects, a static archive and a shared library, links them into Mio
    programs with the compiler built from this source, executes the ELF programs, inspects them with readelf/ldd and checks the rejections. The driver
    exits 0 when something passed even if other checks were SKIP or NOT_RUN, so PASS here additionally requires a report with no FAIL and no NOT_RUN.
    SKIP is limited to what the host may lack (Clang, the ordinary-binary-identity baseline, the Go reference compiler) and is named in the reason; a SKIP is
    never counted as a pass. Raw logs land under logs/linux-c-abi."""
    import json
    Path(work).mkdir(parents=True, exist_ok=True)
    output = report.logs / "linux-c-abi"
    code, out, err, seconds = run(report, "linux-c-abi-run", [sys.executable, ROOT / "tests/ffi/linux-amd64/run.py", "--mio", str(cli), "--output", str(output)], timeout=1800)
    try:
        checks = json.loads((output / "report.json").read_text(encoding="utf-8"))["checks"]
    except (OSError, ValueError, KeyError) as problem:
        report.check("linux-c-abi", "FAIL", "native", "no report: %s (exit %s) | %s" % (problem, code, brief(out + err, 300)), required=False)
        return
    count = lambda status: [item["name"] for item in checks if item.get("status") == status]
    passed, failed, not_run, skipped = count("PASS"), count("FAIL"), count("NOT_RUN"), count("SKIP")
    allowed = ("clang-available", "ordinary-binary-identity", "reference-vm")
    unexpected_skips = [name for name in skipped if name not in allowed]
    problems = []
    if code != 0:
        problems.append("exit %s" % code)
    if failed:
        problems.append("FAIL: %s" % ", ".join(failed))
    if not_run:
        problems.append("NOT_RUN: %s" % ", ".join(not_run))
    if unexpected_skips:
        problems.append("SKIP: %s" % ", ".join(unexpected_skips))
    if not passed:
        problems.append("no check passed")
    detail = "%d PASS, %d FAIL, %d NOT_RUN, %d SKIP%s" % (len(passed), len(failed), len(not_run), len(skipped),
                                                          " (%s)" % ", ".join(skipped) if skipped and not unexpected_skips else "")
    report.check("linux-c-abi", "FAIL" if problems else "PASS", "native", ("; ".join(problems) + " | " if problems else "") + detail, required=False)


def darwin_thread_repro(report, cli, work):
    """Diagnostic (non-required): tests/threads/pingpong_close.mio, run three times with a stack sample of any run that takes longer than 8 seconds."""
    Path(work).mkdir(parents=True, exist_ok=True)
    image = Path(work) / "pingpong-close"
    ok, reason, _ = cli_build(report, "darwin-thread-repro-build", cli, str(ROOT / "tests/threads/pingpong_close.mio"), "darwin-arm64", image)
    if not ok:
        return report.check("darwin-thread-repro", "FAIL", "native", brief(reason, 300), required=False)
    lines, bad = [], 0
    for repeat in range(3):
        code, out, err, seconds = run_sampled(report, "darwin-thread-repro-run-%d" % repeat, [image], timeout=90, sample_after=8)
        good = code == 0 and out == "2000\n2000\n"
        bad += 0 if good else 1
        lines.append("run %d: exit %s after %.1fs stdout %r" % (repeat, code, seconds or 0, out[:60]))
    # bisect: the same sequence with 20000 round trips, and after 26400 thread lifecycles (each run sampled after 25 seconds if it is still running)
    for name, expected in (("pingpong_long", "20000\n20000\n"), ("pingpong_churn", "2000\n2000\n"), ("mpmc_long", "200000\n200000\n")):
        bisect_image = Path(work) / name
        built, why, _ = cli_build(report, "darwin-thread-repro-build-" + name, cli, str(ROOT / "tests/threads" / (name + ".mio")), "darwin-arm64", bisect_image)
        if not built:
            lines.append("%s: build failed: %s" % (name, brief(why, 120)))
            bad += 1
            continue
        code, out, err, seconds = run_sampled(report, "darwin-thread-repro-run-" + name, [bisect_image], timeout=120, sample_after=25)
        bad += 0 if (code == 0 and out == expected) else 1
        lines.append("%s: exit %s after %.1fs stdout %r" % (name, code, seconds or 0, out[:40]))
    report.check("darwin-thread-repro", "FAIL" if bad else "PASS", "native", " | ".join(lines)[:1200], required=False)


def darwin_thread_lockstress(report, cli, work):
    """Closes the gap that --gc-stress compiles the allocation lock out (docs/darwin-thread-heap-exclusion-design.md section 12). Test-only image
    (MIO_ALLOC_LOCK_STRESS=1 with --observe): TLAB allocations and locked refills, with a forced try-failure every fourth locked attempt. It falls back to a
    real collection, with in-lock checks (no stopped world, epoch counter unchanged) that abort the image. Runs repeatedly; PASS needs the exact
    output AND counters proving that BOTH the lock path (alloc_lock_fast, alloc_lock_invariant_checked) and collections/fallback (alloc_epoch_path,
    alloc_lock_forced_fail, gc_count) really ran in every run. The `violate` image polls inside the locked region on purpose and must trip the checks
    in at least one run (detector sensitivity, counted only when the stress image itself passed); an unexpected pass of the control is reported FAIL because the checks would then be untested.
    Non-required until it has passed repeatedly on native runners."""
    import re
    Path(work).mkdir(parents=True, exist_ok=True)
    source = str(ROOT / "tests/threads/alloc_lock_stress.mio")
    expected = "hai\nhai\nhai\nhai\nhai\n3047825\n"
    failures, lines = [], []

    def counters(err):
        found = {}
        for key, value in re.findall(r"mio-(?:thread|gc) ([a-z_]+)=(\d+)", err):
            found[key] = int(value)
        return found

    image = Path(work) / "stress"
    ok, reason, _ = cli_build(report, "darwin-thread-lockstress-build", cli, source, "darwin-arm64", image, extra=("--observe",), env={"MIO_ALLOC_LOCK_STRESS": "1"})
    if not ok:
        report.check("darwin-thread-lockstress", "FAIL", "native", "build failed: " + brief(reason, 300), required=False)
        return
    for repeat in range(6):
        code, out, err, seconds = run_sampled(report, "darwin-thread-lockstress-run-%d" % repeat, [image], timeout=240, sample_after=60)
        c = counters(err or "")
        need = ("tlab_alloc_fast", "tlab_refill", "alloc_lock_fast", "alloc_epoch_path",
                "alloc_lock_forced_fail", "alloc_lock_invariant_checked", "gc_count")
        missing = [k for k in need if not c.get(k)]
        lines.append("run%d exit=%s %.1fs tlab_fast=%s refill=%s fast=%s epoch_path=%s forced=%s checked=%s gc=%s epochs=%s gave_up=%s" % (
            repeat, code, seconds or 0, c.get("tlab_alloc_fast"), c.get("tlab_refill"),
            c.get("alloc_lock_fast"), c.get("alloc_epoch_path"), c.get("alloc_lock_forced_fail"),
            c.get("alloc_lock_invariant_checked"), c.get("gc_count"), c.get("epochs_entered"), c.get("alloc_lock_gave_up")))
        if code != 0 or out != expected:
            failures.append("run %d: exit %s stdout %r stderr %s" % (repeat, code, out[:80], brief(err, 120)))
        elif missing:
            failures.append("run %d: counters absent or zero (%s): the path under test did not run" % (repeat, ",".join(missing)))
    control = Path(work) / "violate"
    ok, reason, _ = cli_build(report, "darwin-thread-lockstress-control-build", cli, source, "darwin-arm64", control, extra=("--observe",), env={"MIO_ALLOC_LOCK_STRESS": "violate"})
    tripped = 0
    stress_failed = bool(failures)
    if ok:
        for repeat in range(4):
            code, out, err, seconds = run_sampled(report, "darwin-thread-lockstress-control-run-%d" % repeat, [control], timeout=240, sample_after=60)
            lines.append("control%d exit=%s %.1fs" % (repeat, code, seconds or 0))
            if code != 0:
                tripped += 1
        if stress_failed:
            # a control that fails because the stress image itself fails shows nothing about the checks
            lines.append("control INCONCLUSIVE: the stress image failed, so a control failure cannot be attributed to the injected violation")
        elif not tripped:
            failures.append("control image (poll inside the lock) never tripped the in-lock checks in 4 runs: detector sensitivity not shown")
    else:
        failures.append("control build failed: " + brief(reason, 200))
    lines.append("control tripped %d of 4%s" % (tripped, " (not attributable)" if stress_failed else ""))
    report.check("darwin-thread-lockstress", "FAIL" if failures else "PASS", "native", ("; ".join(failures) + " | " + " | ".join(lines))[:9000], required=False)


def darwin_thread_alloc_wait(report, cli, work):
    """Deterministic witnesses of the allocation-lock wait guard (docs/darwin-thread-heap-exclusion-design.md section 14), non-required until it has a CI history.
    tests/threads/alloc_wait_deterministic.py runs four cases, `--repeat` times each: `kernel` (the independent C oracle for the ulock wait/wake outcomes),
    `park` (a parked mutator rendezvous with a real stopped Epoch), `errno` (a rejected kernel wait disables further waits) and `owner` (the control that
    must trip the owned-Epoch guard with exit status 90). The script prints `NOT_RUN` and exits 0 on a host that cannot run them, and it exits 0 only if
    every run passed, so PASS here additionally requires one PASS line for every case and repeat and no FAIL line. Raw per-run output stays under logs/."""
    import re
    repeat, cases = 5, ("kernel", "park", "errno", "owner")
    output = report.logs / "thread-alloc-wait"
    code, out, err, seconds = run(report, "darwin-thread-alloc-wait-run", [sys.executable, ROOT / "tests/threads/alloc_wait_deterministic.py", "--mio", str(cli),
                                  "--output", str(output), "--repeat", str(repeat)], timeout=1200)
    results = re.findall(r"^(\w+) (\d+) (PASS|FAIL) exit=", out, re.MULTILINE)
    passed = {(name, int(index)) for name, index, verdict in results if verdict == "PASS"}
    failed = [(name, int(index)) for name, index, verdict in results if verdict == "FAIL"]
    missing = [(name, index) for name in cases for index in range(repeat) if (name, index) not in passed]
    problems = []
    if code != 0:
        problems.append("exit %s" % code)
    if "NOT_RUN" in out:
        problems.append("the witnesses reported NOT_RUN on this host")
    if failed:
        problems.append("failed: %s" % failed)
    if missing:
        problems.append("%d of %d expected case runs have no PASS line" % (len(missing), len(cases) * repeat))
    report.check("darwin-thread-alloc-wait", "FAIL" if problems else "PASS", "native",
                 ("; ".join(problems) if problems else "%d case runs passed (%s)" % (len(passed), ", ".join(cases)))[:900] + " | " + brief(out + err, 300), required=False)


def darwin_thread_faults(report, cli, work, target="darwin-arm64"):
    """Check heap reclamation, stack overflow and compile-time ownership rejections on AArch64."""
    prefix = "darwin" if target == "darwin-arm64" else target
    import importlib.util
    spec = importlib.util.spec_from_file_location("threads_run", ROOT / "tests/threads/run.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    Path(work).mkdir(parents=True, exist_ok=True)
    failures, passed = [], []
    image = Path(work) / "reclaim"
    ok, reason, _ = cli_build(report, f"{prefix}-thread-faults-build-reclaim", cli, str(ROOT / "tests/threads/reclaim.mio"), target, image)
    if not ok:
        failures.append("reclaim: build failed: %s" % brief(reason, 200))
    else:
        for repeat in range(3):
            code, out, err, seconds = run(report, f"{prefix}-thread-faults-run-reclaim-{repeat}", [image], timeout=300)
            if code != 0 or out.encode() != module.PROGRAMS["reclaim"]:
                failures.append("reclaim run %d: exit %s after %.1fs stdout %r stderr %s" % (repeat, code, seconds or 0, out[:80], brief(err, 80)))
                break
        else:
            passed.append("reclaim")
    for name, (before, _signal) in module.FAULTS.items():
        image = Path(work) / name
        ok, reason, _ = cli_build(report, f"{prefix}-thread-faults-build-{name}", cli, str(ROOT / "tests/threads" / (name + ".mio")), target, image)
        if not ok:
            failures.append("%s: build failed: %s" % (name, brief(reason, 200)))
            continue
        seen = []
        for repeat in range(3):
            code, out, err, seconds = run(report, f"{prefix}-thread-faults-run-{name}-{repeat}", [image], timeout=120)
            seen.append(code)
            if code not in (1, -signal.SIGSEGV, -signal.SIGBUS) or out.encode() != before:
                failures.append("%s run %d: exit %s stdout %r, want a controlled runtime error (exit 1) or death by SIGSEGV or SIGBUS after %r" % (name, repeat, code, out[:80], before))
                break
        else:
            passed.append("%s (exit %s)" % (name, ",".join(str(c) for c in seen)))
    for name, code_text in module.NEGATIVE.items():
        code, out, err, _ = run(report, f"{prefix}-thread-faults-negative-{name}",
                                [cli, "build", str(ROOT / "tests/threads" / (name + ".mio")), "--target=" + target, "-o", Path(work) / name], timeout=CLI_BUILD_TIMEOUT)
        if code == 0 or code_text not in (out + err):
            failures.append("%s: expected compile error %s, got exit %s: %s" % (name, code_text, code, brief(err or out, 160)))
        else:
            passed.append("%s rejected with %s" % (name, code_text))
    report.check(f"{prefix}-thread-faults", "FAIL" if failures else "PASS", "native", "; ".join(failures)[:900], passed=passed)


def contract(report, cli, target, reference="", suite="contract"):
    """tests/runtime-abi/run.py --suite contract (RA-1 cases) or differential (former pureLowerPrograms corpus)."""
    output = report.output / ("runtime-abi" if suite == "contract" else "native-differential")
    argv = [sys.executable, ROOT / "tests/runtime-abi/run.py", "--suite", suite, "--mio", cli, "--target", target, "--output", output]
    if reference:
        argv += ["--reference", reference]
    code, out, err, seconds = run(report, "suite-" + suite, argv, timeout=5400)
    native_name = "runtime-abi-contract" if suite == "contract" else "native-differential"
    try:
        results = json.loads((output / "results.json").read_text())["results"]
    except (OSError, ValueError, KeyError):
        return report.check(native_name, "FAIL", "native", "runner produced no results: exit %s %s" % (code, brief(err)))
    ok_all = code == 0
    for engine in ("native", "reference"):
        if engine == "reference" and not reference:
            continue
        items = [r for r in results if r["engine"] in (engine, "contract")]
        bad = [r for r in items if r["status"] not in ("PASS", "NOT_APPLICABLE")]
        excluded = [r for r in items if r["status"] == "NOT_APPLICABLE"]
        name = native_name if engine == "native" else "vm-reference-" + suite
        report.check(name, "PASS" if items and not bad else "FAIL", engine,
                     "; ".join("%s/%s: %s" % (r["case"], r["mode"], r["reason"]) for r in bad)[:600],
                     cases=len({r["case"] for r in items}), passed=len([r for r in items if r["status"] == "PASS"]),
                     seconds=round(seconds, 1))
        if excluded:
            report.check(name + " (excluded)", "NOT_APPLICABLE", engine,
                         "; ".join("%s/%s: %s" % (r["case"], r["mode"], r["reason"]) for r in excluded)[:600], required=False)
        ok_all = ok_all and bool(items) and not bad
    return ok_all


# ---------------------------------------------------------------------------------------------------- linux

def formatter_checks(report, cli, work):
    """`mio fmt`, import organization and the LSP import actions (tests/formatter/verify.py): the same cases run against the Go reference CLI and against
    the native CLI built from this source, with the golden outputs, the rejection of unsafe edits and a program-output comparison before and after
    formatting. The suite was not run by any workflow. Non-required until it has a CI history. PASS needs the driver to exit 0 and report that it ran its
    tests; a missing Go toolchain or a failed build of the reference CLI is NOT_RUN, never a pass."""
    import re
    Path(work).mkdir(parents=True, exist_ok=True)
    reference = Path(work) / "mio-reference"
    code, out, err, seconds = run(report, "formatter-reference-build", ["go", "build", "-o", reference, "./cmd/mio"], timeout=900)
    if code != 0 or not reference.is_file():
        report.check("formatter-differential", "NOT_RUN", "go-reference+native", "the Go reference CLI could not be built: " + brief(err or out, 200), required=False)
        return
    code, out, err, seconds = run(report, "formatter-differential-run", [sys.executable, ROOT / "tests/formatter/verify.py", "--go", reference, "--native", cli], timeout=900)
    text = out + err
    ran = re.search(r"^Ran (\d+) tests? in ", text, re.MULTILINE)
    passed = code == 0 and ran is not None and int(ran.group(1)) > 0 and re.search(r"^OK\s*$", text, re.MULTILINE) is not None
    report.check("formatter-differential", "PASS" if passed else "FAIL", "go-reference+native",
                 ("%s tests, Go reference CLI against the native CLI" % ran.group(1)) if passed else "exit %s: %s" % (code, brief(text, 400)),
                 required=False, seconds=round(seconds, 1))


DARWIN_FLIGHT_RECORDER_SUITES = (
    "core", "priority", "publication", "writer", "seal", "handoff", "gc", "threads", "header", "geometry",
    "reader", "records", "classes", "class-bounds", "producer", "class-checks", "checks", "inspect",
    "inspect-v2", "listing-v2", "build", "options", "",
)


def flight_recorder_check(report, cli, suite="", work=None):
    name, code, out, err, seconds = _flight_recorder_run(report, cli, suite, work)
    report.check(name, "PASS" if code == 0 else "FAIL", "native", brief(err or out), seconds=round(seconds, 1))


def _flight_recorder_run(report, cli, suite="", work=None):
    name = "flight-recorder-" + suite if suite else "darwin-flight-recorder"
    script = ROOT / "tests/runtime-flight-recorder" / suite / "verify.py"
    outdir = Path(work) if work else None
    extra_env = None
    if outdir is not None:
        outdir.mkdir(parents=True, exist_ok=True)
        extra_env = {"TMPDIR": str(outdir), "TMP": str(outdir), "TEMP": str(outdir)}
    code, out, err, seconds = run(report, name, [sys.executable, script, "--mio", cli],
                                  timeout=180 if suite else 420, env=extra_env)
    return name, code, out, err, seconds


def run_flight_recorder_suites(report, cli, work, suites):
    """并行跑独立 verify suite；按 suites 原顺序写入 report.json。"""
    base = Path(work) / "flight-recorder"

    def one(suite):
        return _flight_recorder_run(report, cli, suite, base / (suite or "e2e"))

    for name, code, out, err, seconds in parallel_map(one, suites):
        report.check(name, "PASS" if code == 0 else "FAIL", "native", brief(err or out), seconds=round(seconds, 1))


def build_linux_cli(report, refvm, work, target, smoke_only):
    profile = LINUX_PROFILES[target]
    # Stage A: Go reference frontend -> Mochi; pure-Mio lowerlinux running in the Go VM -> ELF. Explicitly go-hosted.
    mochi = work / (profile["tag"] + ".mochi")
    code, out, err, seconds = run(report, "stage-a-mochi", [refvm, ROOT / "bunko", "mochi", ROOT / (profile["compiler"] + "/main.mio"), mochi])
    if not report.check("stage-a-frontend", "PASS" if code == 0 else "FAIL", "go-hosted",
                        "" if code == 0 else brief(err), seconds=round(seconds, 1),
                        note="Go reference frontend compiles %s to Mochi" % profile["compiler"]):
        return None
    lowering = work / "stage-a-lowering"
    lowering.mkdir(exist_ok=True)
    suffix = EXE.get(target, "")
    compiler_a = work / ("compiler-A" + suffix)
    (lowering / "input.config").write_text(str(mochi))
    (lowering / "output.config").write_text(str(compiler_a))
    code, out, err, seconds = run(report, "stage-a-lowering", [refvm, ROOT / "bunko", "run", ROOT / (profile["stage_a"] + "/main.mio")], cwd=lowering, timeout=3600)
    ok = code == 0 and (profile["aot"] + ": ok") in out and compiler_a.is_file()
    if not report.check("stage-a-lowering", "PASS" if ok else "FAIL", "go-hosted", "" if ok else "exit %s: %s" % (code, brief(err or out)),
                        seconds=round(seconds, 1), note="pure-Mio %s lowering executed by the Go reference VM; not a trusted seed" % target):
        return None
    os.chmod(compiler_a, 0o755)
    report.hashes["compiler-A"] = sha256(compiler_a)
    # Native compiler fixed point
    paths = {"A": compiler_a}
    stages = () if smoke_only else (("A", "B"), ("B", "C"), ("C", "D"))
    for previous, name in stages:
        output = work / ("compiler-" + name + suffix)
        code, out, err, seconds = run(report, "compiler-" + name, [paths[previous]], stdin=("%s\n%s\n" % (profile["compiler"], output)).encode())
        ok = code == 0 and out == profile["tag"] + ": ok\n" and output.is_file()
        if not report.check("compiler-stage-" + name, "PASS" if ok else "FAIL", "native", "" if ok else "exit %s: %s" % (code, brief(err or out)),
                            seconds=round(seconds, 1), built_by=previous):
            return None
        os.chmod(output, 0o755)
        paths[name] = output
        report.hashes["compiler-" + name] = sha256(output)
    if not smoke_only:
        same = report.hashes["compiler-B"] == report.hashes["compiler-C"] == report.hashes["compiler-D"]
        if not report.check("compiler-fixed-point", "PASS" if same else "FAIL", "native",
                            "" if same else "B, C and D differ"):
            return None
    compiler_stage = "A" if smoke_only else "B"
    # CLI: compiler B builds selfhost/cli (CLI A); then the CLI builds itself A -> B -> C -> D
    cli_a = work / ("mio-A" + suffix)
    full = full_source(report, work)
    if target in ("linux-arm64", "windows-arm64"):
        # These AArch64 bootstrap compilers have a 1 GiB arena. Build Core
        # first so the typed native frontend handles the Full resource table.
        # Full self-build fixed points and every subsequent check still run.
        source = Path(tempfile.mkdtemp(prefix="bootstrap-core-source-", dir=work))
        copy_core_selfhost(source)
        shutil.copytree(ROOT / "bunko", source / "bunko")
        core_bootstrap = work / ("mio-bootstrap-core" + suffix)
        code, out, err, seconds = run(report, "cli-core-bootstrap", [paths[compiler_stage]],
                                      stdin=("selfhost/cli\n%s\n" % core_bootstrap).encode(), cwd=source)
        ok = code == 0 and out == profile["tag"] + ": ok\n" and core_bootstrap.is_file()
        if not report.check("cli-core-bootstrap", "PASS" if ok else "FAIL", "native",
                            "" if ok else "exit %s: %s" % (code, brief(err or out)), built_by="compiler-" + compiler_stage):
            return None
        os.chmod(core_bootstrap, 0o755)
        report.hashes["cli-core-bootstrap"] = sha256(core_bootstrap)
        ok, reason, seconds = cli_build(report, "cli-A", core_bootstrap, "selfhost/cli", target, cli_a, cwd=full)
        built_by = "native-core-bootstrap"
    else:
        code, out, err, seconds = run(report, "cli-A", [paths[compiler_stage]], stdin=("selfhost/cli\n%s\n" % cli_a).encode(), cwd=full)
        ok = code == 0 and out == profile["tag"] + ": ok\n" and cli_a.is_file()
        reason = "exit %s: %s" % (code, brief(err or out))
        built_by = "compiler-" + compiler_stage
    if not report.check("cli-stage-A", "PASS" if ok else "FAIL", "native", "" if ok else reason, built_by=built_by):
        return None
    os.chmod(cli_a, 0o755)
    report.hashes["cli-A"] = sha256(cli_a)
    return cli_a if smoke_only else cli_chain(report, cli_a, target, work, checks=True)


def resume_primary(report, work):
    data = json.loads((report.output / "bootstrap-report.json").read_text())
    observed = report.data
    if (data["target"] != report.target or data["suite"] != observed["suite"]
            or data["source_sha"] != observed["source_sha"] or not observed["source_sha"]
            or data["run"]["id"] != observed["run"]["id"]
            or data.get("profile") != "bootstrap" or data["status"] != "PASS"
            or data["failed_required"] or any(row["required"] and row["status"] != "PASS" for row in data["checks"])):
        raise ValueError("checkpoint is not a passing bootstrap from this source and run")
    for name in ("A", "B", "C", "D"):
        for path, key in ((work / ("mio-" + name), "cli-" + name),
                          (work / ("compiler-" + name), "compiler-" + name)):
            if sha256(path) != data["hashes"][key]:
                raise ValueError("checkpoint hash mismatch: " + path.name)
            path.chmod(0o755)
    report.checks.extend(item for item in data["checks"] if item["name"] != "runner-os-arch")
    report.hashes.update(data["hashes"])
    report.data["bootstrap_run"] = data["run"]
    report.check("bootstrap-evidence", "PASS", "host", "verified source, run and compiler hashes")
    return work / "mio-B"


def linux(args, target="linux-amd64"):
    report = Report(target, args.output)
    report.run_examples = args.run_examples
    if not verify_host(report):
        return finish(report)
    work = report.output / "work"
    work.mkdir(exist_ok=True)
    refvm = Path(args.refvm).resolve()
    report.data["profile"] = args.profile
    if getattr(args, "stage_a", ""):
        cli, done = start_from_stage_a(report, target, work, args.stage_a, args.expect_sha256, args.profile == "smoke")
        if done is not None:
            return done
        if cli is None:
            return finish(report)
        check_cross_equals_native(report)
    elif args.resume_primary:
        try:
            cli = resume_primary(report, work)
        except (OSError, ValueError, KeyError) as error:
            report.check("bootstrap-evidence", "FAIL", "host", str(error))
            return finish(report)
    else:
        cli = build_linux_cli(report, refvm, work, target, args.profile == "smoke")
        if cli is None:
            return finish(report)
        if args.profile == "smoke":
            return secondary_smoke(report, cli, target, work)
    if args.prepare_primary:
        report.data["profile"] = "bootstrap"
        if args.cross_targets:
            cross_stage_a(report, cli, work, args.cross_targets)
        report.save()
        shutil.copyfile(report.output / "report.json", report.output / "bootstrap-report.json")
        return 0 if report.data["status"] == "PASS" else 1
    core = core_chain(report, cli, target, work, checks=True)
    if core is None:
        return finish(report)
    embedded_checks(report, cli, core, target, work)
    if args.profile == "package":
        report.check("comprehensive-native-suite", "NOT_RUN", "native",
                     "package profile preserves fixed-point and embedded Bunko evidence; native runtime tests are in Native / required",
                     required=False)
        cross_stage_a(report, cli, work)
        return finish(report)
    if target == "linux-amd64":
        linux_ffi_embedded(report, cli, core, work)
        for suite in ("header", "geometry", "reader", "records", "classes", "class-bounds", "producer", "class-checks", "checks", "inspect", "inspect-v2", "listing-v2", "options"):
            flight_recorder_check(report, cli, suite)
    smoke(report, cli, target, work)
    mio_run_protocol(report, cli, work)
    os_process_protocol(report, cli, work)
    mio_test_protocol(report, cli, work)
    native_mio_test(report, cli, skips_allowed=True, target=target)
    gpu_c_abi(report, cli, work / "gpu-c-abi")
    contract(report, cli, target, reference=str(refvm))
    contract(report, cli, target, reference=str(refvm), suite="differential")
    if target == "linux-amd64":
        linux_c_abi(report, cli, work / "linux-c-abi")
        linux_dynamic_libraries(report, cli, work / "linux-dynamic-libraries")
        linux_shared(report, cli, work / "linux-shared")
    if target != "linux-amd64":
        # The remaining steps are specific to the amd64 hub: the x86-64 runtime chain and the cross-built Stage A images.
        thread_checks(report, cli, target, work / "threads")
        reactor_checks(report, cli, target, work)
        return finish(report, cli)
    thread_checks(report, cli, target, work / "threads")
    reactor_checks(report, cli, target, work)
    formatter_checks(report, cli, work / "formatter")
    chain = work / "runtime-chain"
    chain.mkdir(exist_ok=True)
    code, out, err, seconds = run(report, "linux-runtime-chain", [sys.executable, ROOT / "bunko/kiso/runtime/os/linux/check_chain.py"],
                                  env=dict(MIO_CI_MIO=str(cli), MIO_CI_MODULE_DIR=str(chain)), timeout=1800)
    executed = "execution: NOT_RUN" not in out + err
    report.check("linux-runtime-chain", "PASS" if code == 0 and executed else "FAIL", "native",
                 "" if code == 0 and executed else "exit %s: %s" % (code, brief(err or out)), seconds=round(seconds, 1),
                 note="kiso/runtime/ir -> cpu/amd64 -> x86_64 -> elf image built by a native Mio program and executed")
    # OS thread primitives (raw clone, futex join, FS-base TLS): a real multi-threaded image built by a native Mio program.
    threads = work / "thread-witness"
    threads.mkdir(exist_ok=True)
    code, out, err, seconds = run(report, "linux-thread-witness", [sys.executable, ROOT / "bunko/kiso/runtime/os/linux/check_threads.py"],
                                  env=dict(MIO_CI_MIO=str(cli), MIO_CI_MODULE_DIR=str(threads)), timeout=1800)
    executed = "execution: NOT_RUN" not in out + err
    report.check("linux-thread-witness", "PASS" if code == 0 and executed else "FAIL", "native",
                 "" if code == 0 and executed else "exit %s: %s" % (code, brief(err or out)), seconds=round(seconds, 1),
                 note="OS threads only (not managed by the collector): 4 clone threads, futex join, per-thread TLS, exact contended counter, release/acquire, 20 runs")
    if not args.resume_primary:
        cross_stage_a(report, cli, work)
    return finish(report, cli)


CROSS_TARGETS = ("darwin-arm64", "windows-amd64", "darwin-amd64", "linux-arm64", "windows-arm64")


def cross_stage_a(report, cli, work, targets=CROSS_TARGETS):
    # Stage A of the other targets, cross-built by two native generations that must agree
    seeds = report.output / "stage-a"
    seeds.mkdir(exist_ok=True)
    manifest = {}
    source = full_source(report, work)
    for target in targets:
        name = "mio-%s%s" % (target, EXE.get(target, ""))
        first, second = seeds / name, work / ("again-" + name)
        ok1, reason1, _ = cli_build(report, "cross-" + target, cli, "selfhost/cli", target, first, cwd=source)
        ok2, reason2, _ = cli_build(report, "cross-again-" + target, work / "mio-C", "selfhost/cli", target, second, cwd=source)
        ok = ok1 and ok2 and sha256(first) == sha256(second)
        reason = "" if ok else (reason1 if not ok1 else reason2 if not ok2 else "generations B and C cross-build different images")
        if report.check("cross-stage-a " + target, "PASS" if ok else "FAIL", "native", reason, sha256=sha256(first) if ok1 else ""):
            manifest[target] = dict(file=name, sha256=sha256(first), built_by="linux-amd64 cli-B", source_sha=report.data["source_sha"])
            report.hashes["stage-a-" + target] = manifest[target]["sha256"]
    (seeds / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")
    if "windows-amd64" in targets:
        windows_echo = work / "cross-tcp-echo-server.exe"
        ok, reason, seconds = cli_build(report, "windows-tcp-cross-build", cli, ECHO_SERVER, "windows-amd64", windows_echo)
        report.check("windows-tcp-cross-build", "PASS" if ok else "FAIL", "cross-build", "" if ok else reason,
                     seconds=round(seconds, 1))
        if ok:
            windows_tcp_pe(report, windows_echo, "windows-tcp-cross-pe")
        else:
            report.check("windows-tcp-cross-pe", "NOT_RUN", "pe-static", "cross build failed")
    if os.environ.get("GITHUB_OUTPUT"):
        with open(os.environ["GITHUB_OUTPUT"], "a") as stream:
            if not report.data["failed_required"] and set(manifest) == set(targets):
                stream.write("stage_a_ready=true\n")
            for target, item in manifest.items():
                stream.write("%s=%s\n" % (target.replace("-", "_"), item["sha256"]))


# ---------------------------------------------------------------------------------------------------- darwin / windows

def verify_stage_a(report, target, stage_a_arg, expected, prefix=""):
    """Verify a downloaded cross-built CLI against its manifest and producer output."""
    stage_a = Path(stage_a_arg).resolve()
    manifest_sha = ""
    try:
        manifest_sha = json.loads((stage_a.parent / "manifest.json").read_text())[target]["sha256"]
    except (OSError, ValueError, KeyError):
        pass
    actual = sha256(stage_a) if stage_a.is_file() else ""
    ok = bool(actual) and actual == expected == manifest_sha
    if report.check(prefix + "stage-a-sha256", "PASS" if ok else "FAIL", "host",
                    "" if ok else "downloaded %s, job output %s, manifest %s" % (actual or "missing", expected, manifest_sha or "missing"),
                    sha256=actual, provenance="cross-built by the native linux-amd64 CLI of this run (go-hosted root)"):
        return stage_a, actual
    return None, actual


def start_from_stage_a(report, target, work, stage_a_arg, expected, smoke_only):
    """Verify a Linux cross-built Stage A CLI and run B->C->D fixed points on the target host."""
    stage_a, actual = verify_stage_a(report, target, stage_a_arg, expected)
    if stage_a is None:
        return None, finish(report)
    report.hashes["cli-A"] = actual
    first = work / stage_a.name
    shutil.copyfile(stage_a, first)
    if not is_windows(target):
        os.chmod(first, 0o755)
    if smoke_only:
        return None, secondary_smoke(report, first, target, work)
    # A quick signal that Stage A works on this host before the long self-builds.
    smoke(report, first, target, work / "smoke-A", label_prefix="stage-a-")
    return cli_chain(report, first, target, work, checks=True), None


def check_cross_equals_native(report):
    """Require the Linux cross-built Stage A (A) to be byte-identical to this host's native build (B)."""
    same = report.hashes["cli-A"] == report.hashes["cli-B"]
    report.check("cross-equals-native", "PASS" if same else "FAIL", "native",
                 "" if same else "the Linux cross build (A) differs from this host's native build (B)")


def check_original_cross_build(report, target, work, stage_a_arg, expected):
    """Keep the original-source cross/native equality check when the suite uses candidate inputs."""
    stage_a, actual = verify_stage_a(report, target, stage_a_arg, expected, prefix="original-")
    if stage_a is None:
        return
    source = resolve_git_root(ROOT)
    if source is None or source == ROOT or "distribution_input" not in report.data:
        report.check("original-cross-equals-native", "FAIL", "native",
                     "a prepared distribution checkout inside the original source tree is required")
        return
    build_source = source
    if not (source / RESOURCE_DATA).is_file():
        build_source = work / "original-full-source"
        if build_source.exists():
            shutil.rmtree(build_source)
        shutil.copytree(source / "selfhost", build_source / "selfhost",
                        ignore=shutil.ignore_patterns(RESOURCE_DATA.name))
        shutil.copytree(source / "bunko", build_source / "bunko")
        embed_bunko(build_source)
    original_cli = work / "mio-original-A"
    shutil.copyfile(stage_a, original_cli)
    original_cli.chmod(0o755)
    output = work / "mio-original-B"
    ok, reason, seconds = cli_build(report, "original-cli-B", original_cli, "selfhost/cli", target, output,
                                    cwd=build_source, env={"MIO_BUNKO": build_source / "bunko"})
    rebuilt = sha256(output) if ok else ""
    same = actual == rebuilt
    report.check("original-cross-equals-native", "PASS" if same else "FAIL", "native",
                 "" if same else ("the original Linux cross build differs from the native build" if ok else reason),
                 A=actual, B=rebuilt, seconds=round(seconds, 1))


def skipped_darwin_thread_stress(report):
    reason = "opt-in with --run-thread-stress for local runs and scheduled Full CI"
    for name in ("observed-cli-build", "observed-self-build",
                 "darwin-worker-baseline", "darwin-thread-probe", "darwin-thread-epochs",
                 "darwin-thread-lockstress", "darwin-thread-alloc-wait", "darwin-thread-repro",
                 "darwin-thread-bench",
                 "darwin-thread-phases-baseline", "darwin-thread-phases", "darwin-thread-start-repeat",
                 "darwin-pthread-burst", "darwin-thread-observe"):
        report.check(name, "NOT_RUN", "native", reason, required=False)


PACKAGE_SUITE_REASON = ("package profile preserves fixed-point and embedded Bunko evidence; "
                        "native runtime tests are in Native / required")


def save_package_report(report, output):
    """Record the package checks from the shared bootstrap under the package profile."""
    package = Report(report.target, output)
    package.data.update(report.data, profile="package", checks=package.checks)
    package.checks.extend(report.checks)
    package.check("comprehensive-native-suite", "NOT_RUN", "native", PACKAGE_SUITE_REASON, required=False)


def follower(args, target):
    report = Report(target, args.output)
    report.data["profile"] = args.profile
    report.run_examples = args.run_examples
    if not verify_host(report):
        return finish(report)
    work = report.output / "work"
    work.mkdir(exist_ok=True)
    cli, done = start_from_stage_a(report, target, work, args.stage_a, args.expect_sha256, args.profile == "smoke")
    if done is not None:
        return done
    if cli is not None:
        core = core_chain(report, cli, target, work, checks=True)
        if core is not None:
            embedded_checks(report, cli, core, target, work)
        check_cross_equals_native(report)
        if args.profile == "package":
            report.check("comprehensive-native-suite", "NOT_RUN", "native", PACKAGE_SUITE_REASON, required=False)
            return finish(report)
        if target == "darwin-arm64" and args.package_report:
            save_package_report(report, args.package_report)
            check_original_cross_build(report, target, work, args.original_stage_a, args.original_sha256)
        smoke(report, cli, target, work)
        if target == "darwin-arm64":
            run_flight_recorder_suites(report, cli, work, DARWIN_FLIGHT_RECORDER_SUITES)
            darwin_thread_core(report, cli, work / "thread-core")
            darwin_thread_programs(report, cli, work / "thread-programs")
            darwin_thread_faults(report, cli, work / "thread-faults")
            if args.run_thread_stress:
                darwin_profile(report, cli, work)
                darwin_worker_baseline(report, cli, work / "worker-baseline")
                darwin_thread_probe(report, cli, work / "thread-probe")
                darwin_thread_epochs(report, cli, work / "thread-epochs")
                darwin_thread_lockstress(report, cli, work / "thread-lockstress")
                darwin_thread_alloc_wait(report, cli, work / "thread-alloc-wait")
                darwin_thread_repro(report, cli, work / "thread-repro")
                darwin_thread_bench(report, cli, work / "thread-bench")
                darwin_thread_phases(report, cli, work / "thread-phases")
                darwin_thread_observe(report, cli, work / "thread-observe")
            else:
                skipped_darwin_thread_stress(report)
            code, out, err, seconds = run(report, "window-abi", ["bash", examples_native.GUI_SHIMS / "test.sh",
                                                              cli, ROOT / "bunko", work / "window-abi"])
            report.check("mio-test bunko/kiso/window/native/macos", "PASS" if code == 0 else "FAIL",
                         "native", brief(err or out) if code else "", seconds=round(seconds, 1))
            darwin_c_abi(report, cli, work / "c-abi")
            gpu_c_abi(report, cli, work / "gpu-c-abi")
            darwin_dylib(report, cli)
            if core is not None:
                darwin_dylib(report, core, full=False)
        mio_run_protocol(report, cli, work)
        os_process_protocol(report, cli, work)
        mio_test_protocol(report, cli, work)
        # darwin-arm64 is the primary target: every test must run there. Elsewhere a test may skip with its own reason
        # (Mach-O images that need a macOS host); skips are reported separately and never count as passes.
        native_mio_test(report, cli, skips_allowed=target != "darwin-arm64", target=target)
        thread_checks(report, cli, target, work / "threads")
        reactor_checks(report, cli, target, work)
        if target == "windows-amd64":
            windows_tcp_wildcard(report, cli, work)
            windows_thread_tcp(report, cli, work)
            windows_ffi_checks(report, cli)
        contract(report, cli, target)
        contract(report, cli, target, suite="differential")
    return finish(report, cli)


def text_section_offset(image):
    """File offset of __TEXT,__text in a 64-bit Mach-O (code word 0 of the symbol map)."""
    data = Path(image).read_bytes()
    count = struct.unpack_from("<I", data, 16)[0]; at = 32
    for _ in range(count):
        command, size = struct.unpack_from("<II", data, at)
        if command == 0x19:
            sections = struct.unpack_from("<I", data, at + 64)[0]
            for index in range(sections):
                base = at + 72 + index * 80
                if data[base:base + 16].rstrip(b"\0") == b"__text":
                    return struct.unpack_from("<I", data, base + 48)[0]
        at += size
    return None


def sample_profile(sample_text, image, symbols_path):
    """Leaf counts of /usr/bin/sample output mapped to Mio function / runtime label names."""
    import bisect
    text_offset = text_section_offset(image)
    entries = []
    for line in Path(symbols_path).read_text().splitlines():
        word, _, name = line.partition(" ")
        if word.isdigit():
            entries.append((int(word), name))
    entries.sort()
    words = [w for w, _ in entries]
    counts = {}
    section = sample_text.split("Sort by top of stack", 1)
    rows = section[1] if len(section) == 2 else ""
    for match in re.finditer(r"\+ (0x[0-9a-f]+)\s+\[0x[0-9a-f]+\]\s+(\d+)\s*$", rows, re.M):
        offset, count = int(match.group(1), 16), int(match.group(2))
        name = "?"
        if text_offset is not None and offset >= text_offset:
            index = bisect.bisect_right(words, (offset - text_offset) // 4) - 1
            if index >= 0:
                name = entries[index][1]
        counts[name] = counts.get(name, 0) + count
    total = sum(counts.values()) or 1
    return [(name, count, round(100.0 * count / total, 1)) for name, count in sorted(counts.items(), key=lambda kv: -kv[1])[:40]]


def darwin_profile(report, cli, work):
    """Self-build of the CLI by an observation build of itself: the collector/memory counters, the time and peak RSS of
    a real compiler workload on this host, and (diagnostic only) a /usr/bin/sample leaf profile mapped through the
    build's symbol map. Observation must not change behaviour, so the output must equal B."""
    source = full_source(report, work)
    observed = work / "mio-observed"
    symbols = work / "mio-observed.symbols"
    ok, reason, seconds = cli_build(report, "observed-build", cli, "selfhost/cli", "darwin-arm64", observed,
                                    extra=("--observe", "--emit-symbols", str(symbols)), cwd=source)
    if not report.check("observed-cli-build", "PASS" if ok else "FAIL", "native", "" if ok else reason, seconds=round(seconds, 1)):
        return
    output = work / "mio-from-observed"
    log = report.logs / "observed-self-build.log"
    argv = ["/usr/bin/time", "-l", str(observed), "build", "selfhost/cli", "--target=darwin-arm64", "-o", str(output)]
    started = time.monotonic()
    with open(log, "wb") as stream:
        stream.write(("$ %s\n" % " ".join(argv)).encode())
        child = subprocess.Popen(argv, cwd=source, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                 env=dict(os.environ, MIO_BUNKO=str(source / "bunko")))
        sample_text = ""
        compiler = None
        for _ in range(50):
            time.sleep(0.1)
            found = subprocess.run(["pgrep", "-P", str(child.pid)], capture_output=True, text=True).stdout.split()
            if found:
                compiler = found[0]; break
        if compiler and Path("/usr/bin/sample").exists():
            sampled = subprocess.run(["/usr/bin/sample", compiler, "60", "2", "-mayDie"], capture_output=True, text=True, timeout=300)
            sample_text = sampled.stdout
            (report.logs / "observed-self-build.sample.txt").write_text(sample_text + sampled.stderr)
        try:
            out, err = child.communicate(timeout=CLI_BUILD_TIMEOUT)
            code = child.returncode
        except subprocess.TimeoutExpired:
            child.kill(); out, err = child.communicate(); code = None
        stream.write(b"--- stdout\n" + out + b"\n--- stderr\n" + err)
    seconds = time.monotonic() - started
    err = err.decode(errors="replace")
    counters = dict(re.findall(r"mio-gc (\w+)=(\d+)", err))
    timing = dict((name, float(value)) for value, name in re.findall(r"([\d.]+) (real|user|sys)", err))
    same = code == 0 and output.is_file() and sha256(output) == report.hashes.get("cli-B")
    profile = sample_profile(sample_text, observed, symbols) if sample_text else []
    report.check("observed-self-build", "PASS" if same else "FAIL", "native",
                 "" if same else "exit %s or output differs from cli-B: %s" % (code, brief(err)),
                 seconds=round(seconds, 1), peak_rss_mib=peak_rss_mib(err), time=timing, gc=counters, profile=profile)
    print("    profile: time %s rss %d MiB top %s" % (timing, peak_rss_mib(err), profile[:12]), flush=True)


def finish(report, cli=None):
    windows_echo = report.target == "windows-amd64" and cli is not None
    if report.run_examples or windows_echo:
        output = report.output / "examples" if report.run_examples else report.logs / "windows-tcp-echo"

        def inspect_winsock(name, image):
            role = "server" if name == "tcp_echo_server.mio" else "client"
            return windows_tcp_pe(report, image, f"windows-tcp-echo-{role}-pe")

        results = examples_native.run_suite(
            cli, report.target, output, STARTED + BUDGET_SECONDS, tcp_only=not report.run_examples,
            inspect_tcp_image=inspect_winsock if windows_echo else None,
        )
        if windows_echo:
            windows_tcp_echo_checks(report, results, output)
        for item in results if report.run_examples else ():
            details = dict(item)
            name = details.pop("name")
            details["logs"] = {key: "examples/" + path for key, path in details["logs"].items()}
            report.check("example " + name, **details)
    report.save()
    print("%s: %s" % (report.target, report.data["status"]))
    if report.data["failed_required"]:
        print("failed required checks: " + ", ".join(report.data["failed_required"]))
    return 0 if report.data["status"] == "PASS" else 1


# ---------------------------------------------------------------------------------------------------- summary

def select_reports(args):
    """Keep one complete artifact directory per target, even on a partial rerun."""
    reports = Path(args.reports)
    output = Path(args.output)
    output.mkdir(parents=True, exist_ok=True)
    for target in TARGETS.values():
        prefix = f"native-report-{target}-{args.run_id}-"
        candidates = [
            (int(attempt), path)
            for path in reports.glob(prefix + "*")
            if path.is_dir() and re.fullmatch(r"[1-9][0-9]*", attempt := path.name[len(prefix):])
        ]
        if candidates:
            # Required checks and matrix evidence must both come from this attempt.
            # If its report is missing or invalid, the gate will fail for that target.
            _, newest = max(candidates)
            newest.rename(output / f"native-report-{target}")
    return 0


def summary(args):
    rows, overall, combined = [], "PASS", {}
    engine_rows = []
    expected_source = source_revision()
    expected_run = os.environ.get("GITHUB_RUN_ID")
    found = {}
    for path in sorted(Path(args.reports).rglob("report.json")):
        try:
            data = json.loads(path.read_text())
        except ValueError:
            continue
        if data.get("suite") == "native-platforms":
            found[data.get("target")] = path
    expected_profiles = dict(item.split("=", 1) for item in getattr(args, "expect_profile", ()))
    for target in (args.targets.split(",") if args.targets else ("linux-amd64", "darwin-arm64", "windows-amd64")):
        path = found.get(target)
        if path is None:
            overall = "FAIL"
            rows.append("| %s | NOT_RUN | report missing | — | NOT_RUN |" % target)
            combined[target] = dict(status="NOT_RUN")
            continue
        data = json.loads(path.read_text())
        combined[target] = data
        evidence_errors = []
        if not expected_source or data.get("source_sha") != expected_source:
            evidence_errors.append("report source %r does not match checkout %r"
                                   % (data.get("source_sha"), expected_source))
        if expected_run and data.get("run", {}).get("id") != expected_run:
            evidence_errors.append("report does not belong to workflow run %s" % expected_run)
        expected_profile = expected_profiles.get(target)
        if expected_profile and data.get("profile", "full") != expected_profile:
            evidence_errors.append("report profile %r does not match %r" % (data.get("profile"), expected_profile))
        if not any(item["required"] for item in data["checks"]):
            evidence_errors.append("report contains no required checks")
        if evidence_errors:
            data["checks"].append(dict(name="report-evidence", status="FAIL", engine="host",
                                       required=True, reason=". ".join(evidence_errors)))
        if (args.run_examples or target in getattr(args, "expect_examples", ())) and expected_profile not in ("smoke", "package"):
            checks = {item["name"]: item for item in data["checks"]}
            excluded = examples_native.exclusions(target)
            names = {"inventory", examples_native.PE_EXECUTION} | examples_native.PROGRAMS.keys() | examples_native.TESTS.keys() | examples_native.GUI_PROGRAMS
            for name in sorted(names):
                label = "example " + name
                if label not in checks:
                    data["checks"].append(dict(name=label, status="NOT_RUN", engine="native", required=name not in excluded,
                                               reason="example check missing from platform report"))
        data["failed_required"] = [item["name"] for item in data["checks"] if item["required"] and item["status"] != "PASS"]
        status = "FAIL" if data["status"] != "PASS" or data["failed_required"] else "PASS"
        data["status"] = status
        if status != "PASS":
            overall = "FAIL"
        counts = {True: {}, False: {}}
        engines = {}
        for item in data["checks"]:
            group = counts[item["required"]]
            group[item["status"]] = group.get(item["status"], 0) + 1
            engine = engines.setdefault(item["engine"], {})
            engine[item["status"]] = engine.get(item["status"], 0) + 1
        for engine, statuses in sorted(engines.items()):
            totals = ", ".join(f"{key} {value}" for key, value in sorted(statuses.items()))
            engine_rows.append(f"| {target} | {engine} | {totals} |")
        required, optional = (", ".join(f"{key} {value}" for key, value in sorted(group.items())) or "—"
                              for group in counts.values())
        rows.append(f"| {target} | {status} | {required} | {optional} | {data['seed']['status']} |")
    job_variables = {
        "linux": "NATIVE_LINUX_JOB_RESULT",
        "follower": "NATIVE_FOLLOWER_JOB_RESULT",
        "darwin-arm64": "NATIVE_DARWIN_ARM64_JOB_RESULT",
        "windows-amd64": "NATIVE_WINDOWS_AMD64_JOB_RESULT",
        "linux-arm64": "NATIVE_LINUX_ARM64_JOB_RESULT",
        "darwin-amd64": "NATIVE_DARWIN_AMD64_JOB_RESULT",
        "windows-arm64": "NATIVE_WINDOWS_ARM64_JOB_RESULT",
        "bootstrap": "NATIVE_BOOTSTRAP_JOB_RESULT",
        "linux-compat": "NATIVE_LINUX_COMPAT_JOB_RESULT",
    }
    jobs = {name: os.environ[variable] for name, variable in job_variables.items() if variable in os.environ}
    if any(result != "success" for result in jobs.values()):
        overall = "FAIL"
    text = ["## Native verification: %s" % overall, "",
            "Stage A is go-hosted (Go reference VM runs the pure-Mio Linux lowering); the trusted Native V21 Seed is "
            "NOT_RUN. Native execution, builds and static PE checks are recorded separately.", "",
            "| target | required gate | required checks | optional checks | seed |", "|---|---|---|---|---|", *rows, "",
            "| target | verification engine | recorded outcomes |", "|---|---|---|", *engine_rows, ""]
    if expected_profiles:
        text.extend(["Coverage requested: " + ", ".join(
            f"{target} ({profile})" for target, profile in expected_profiles.items()), ""])
    text.extend(f"- Native {name} job: {result}" for name, result in jobs.items() if result != "success")
    for target, data in combined.items():
        for item in data.get("checks", []):
            if item["status"] != "PASS":
                text.append("- %s `%s` %s (%s, %s): %s" % (target, item["name"], item["status"], item["engine"], "required" if item["required"] else "optional", item["reason"]))
    output = Path(args.output)
    output.mkdir(parents=True, exist_ok=True)
    (output / "native-summary.json").write_text(json.dumps(dict(status=overall, jobs=jobs, targets=combined), indent=2) + "\n")
    (output / "native-summary.md").write_text("\n".join(text) + "\n")
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as stream:
            stream.write("\n".join(text) + "\n")
    print("\n".join(text))
    return 0 if overall == "PASS" else 1


def main():
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("linux", "linux-arm64", "darwin-amd64", "windows-arm64"):
        p = sub.add_parser(name)
        p.add_argument("--refvm", required=True)
        p.add_argument("--output", required=True)
        p.add_argument("--profile", choices=("full", "package") if name == "linux" else ("full", "smoke"),
                       default="full")
        if name == "linux":
            phase = p.add_mutually_exclusive_group()
            phase.add_argument("--prepare-primary", action="store_true")
            phase.add_argument("--resume-primary", action="store_true")
            p.add_argument("--cross-targets", default=",".join(CROSS_TARGETS),
                           help="comma-separated Stage A follower targets for --prepare-primary; empty disables cross builds")
        else:
            p.set_defaults(prepare_primary=False, resume_primary=False)
            p.add_argument("--stage-a", default="", help="optional cross-built Stage A CLI from Linux bootstrap")
            p.add_argument("--expect-sha256", default="", help="expected SHA-256 of --stage-a")
    for name in ("darwin", "windows"):
        p = sub.add_parser(name)
        p.add_argument("--stage-a", required=True)
        p.add_argument("--expect-sha256", required=True)
        p.add_argument("--output", required=True)
        p.add_argument("--profile", choices=("full", "package") if name == "darwin" else ("full", "package", "smoke"),
                       default="full")
        if name == "darwin":
            p.add_argument("--run-thread-stress", action="store_true",
                           help="include heavyweight optional Darwin thread stress checks (full profile only)")
            p.add_argument("--package-report", type=Path,
                           help="also record package-profile evidence from the shared bootstrap")
            p.add_argument("--original-stage-a", help="original-source Stage A for the shared bootstrap")
            p.add_argument("--original-sha256", help="expected SHA-256 of the original-source Stage A")
    p = sub.add_parser("summary")
    p.add_argument("--reports", required=True)
    p.add_argument("--output", required=True)
    p.add_argument("--targets", default="", help="comma-separated targets that must all have a report (default: the three release targets)")
    p.add_argument("--expect-examples", action="append", default=[], choices=TARGETS.values())
    p.add_argument("--expect-profile", action="append", default=[], metavar="TARGET=PROFILE")
    p = sub.add_parser("select-reports")
    p.add_argument("--reports", required=True)
    p.add_argument("--output", required=True)
    p.add_argument("--run-id", required=True, type=int)
    for command in sub.choices.values():
        command.add_argument("--run-examples", action="store_true")
    args = parser.parse_args()
    if getattr(args, "profile", "full") != "full" and (
            args.run_examples or getattr(args, "prepare_primary", False) or getattr(args, "resume_primary", False)):
        parser.error("examples and primary bootstrap phases require the full profile")
    if args.command == "linux":
        args.cross_targets = args.cross_targets.split(",") if args.cross_targets else []
        if set(args.cross_targets) - set(CROSS_TARGETS):
            parser.error("--cross-targets must name supported primary followers")
        return linux(args)
    if args.command in ("linux-arm64", "darwin-amd64", "windows-arm64"):
        if bool(args.stage_a) != bool(args.expect_sha256):
            parser.error("--stage-a and --expect-sha256 must be provided together")
        return linux(args, TARGETS[args.command])
    if args.command == "summary":
        return summary(args)
    if args.command == "select-reports":
        return select_reports(args)
    if args.command == "darwin":
        if args.run_thread_stress and args.profile != "full":
            parser.error("--run-thread-stress requires the full profile")
        shared = (args.package_report, args.original_stage_a, args.original_sha256)
        if any(shared) and (not all(shared) or args.profile != "full"):
            parser.error("the shared bootstrap requires the full profile, --package-report, "
                         "--original-stage-a and --original-sha256")
        if args.package_report and args.package_report.resolve() == Path(args.output).resolve():
            parser.error("--package-report must use a distinct output directory")
    return follower(args, TARGETS[args.command])


if __name__ == "__main__":
    sys.exit(main())
