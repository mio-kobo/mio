"""Exercise public build/run recording options with native CLI processes."""

import argparse
import json
from pathlib import Path
import platform
import subprocess
import sys
import tempfile

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
from build.verify import require, signed_pages
from harness import ROOT, run, trace_streams


def invoke(mio, cwd, args, status=0, language="en-US"):
    with subprocess.Popen([mio, "--lang=" + language, "--color=never", *args], cwd=cwd,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE) as proc:
        try:
            out, err = proc.communicate(timeout=120)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.communicate()
            raise
        require(proc.returncode == status, f"{args}: exit {proc.returncode}, {err[:300]!r}")
        return proc.pid, out, err


def lifetime(path):
    rings = trace_streams(path.read_bytes(), 1)
    require([r[2] for r in rings[0]] == [1, 2], "expected scalar process lifetime")
    require(path.stat().st_mode & 0o777 == 0o600, "trace file permissions")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mio", type=Path, required=True)
    parser.add_argument("--baseline", type=Path, help="parent CLI for ordinary build comparison")
    args = parser.parse_args()
    mio = args.mio.resolve()
    host = platform.system(), platform.machine()
    require(host in [("Darwin", "arm64"), ("Linux", "x86_64")], "unsupported native test host")
    locales = {lang: json.loads((ROOT / f"selfhost/i18n/locales/{lang}.json").read_text())["messages"]
               for lang in ("zh-CN", "en-US")}
    with tempfile.TemporaryDirectory(prefix="mio-record-options-") as tmp:
        work = Path(tmp)
        source = work / "scalar.mio"
        source.write_text("chant(42);\n")
        for lang, tr in locales.items():
            for command in ("run", "build"):
                _, help_text, err = invoke(mio, work, ["help", command], language=lang)
                require(not err and b"--record[=<file>]" in help_text and b"--record-memory" in help_text,
                        f"{lang} {command} help is missing recording options")
            for opts, key in [(["run", "--record="], "missing_path"), (["build", "--record", "--record-memory"], "conflicting_modes"),
                              (["check", "--record"], "invalid_options"), (["build", "--record", "--target=linux-amd64"], "invalid_options"),
                              (["build", "--record", "--kind=dylib"], "invalid_options"),
                              (["build", "--record", "--emit=dll"], "invalid_options"),
                              (["build", "--record", "--emit=object"], "invalid_options"),
                              (["build", "--record", "--emit-symbols", "sym"], "invalid_options")]:
                _, out, err = invoke(mio, work, [*opts, source], 2, lang)
                require(not out and err == ("E_TRACE " + tr["trace." + key] + "\n").encode(), f"{lang}: {opts} diagnostic")
        require(set(work.iterdir()) == {source}, "invalid options produced an artifact")
        if args.baseline:
            ordinary = work / "ordinary"
            images = []
            for compiler in (args.baseline.resolve(), mio):
                _, out, err = invoke(compiler, work, ["build", source, "-o", ordinary])
                require(not (out or err) and run([ordinary], work) == b"42\n", "ordinary build/run output changed")
                images.append(ordinary.read_bytes())
            require(images[0] == images[1], "disabled recording changed the ordinary image")
        image = work / "program"
        name = "recording sample.mttd"
        target = ["--target=darwin-arm64"]
        _, out, err = invoke(mio, work, ["build", *target, "--record=" + name, source, "-o", image])
        require(not (out or err) and not (work / name).exists(), "build recorded before running")
        digest = signed_pages(image)
        if host[0] == "Linux":
            for command in ("build", "run"):
                _, out, err = invoke(mio, work, [command, "--record", source], 2, "zh-CN")
                require(not out and err == ("E_TRACE " + locales["zh-CN"]["trace.invalid_options"] + "\n").encode(),
                        "Linux native recording target gate")
            print(f"Linux native target rejected recording; cross-built Darwin signed image sha256={digest}")
            return
        run(["codesign", "--verify", "--strict", image], work)
        require(run([image], work) == b"42\n", "recorded build changed stdout")
        lifetime(work / name)
        original = (work / name).read_bytes()
        tr = locales["zh-CN"]
        other = "new trace.mttd"
        _, out, err = invoke(mio, work, ["run", "--record=" + other, source], language="zh-CN")
        require(out == b"42\n" and err == (tr["trace.output"].replace("{0}", other) + "\n").encode(), "explicit recorded run")
        lifetime(work / other)
        _, out, err = invoke(mio, work, ["run", "--record=" + name, source], 74, "zh-CN")
        notice = tr["trace.output"].replace("{0}", name) + "\n"
        require(not out and err == (notice + "E_TRACE " + tr["trace.init_failed"] + "\n").encode() and
                (work / name).read_bytes() == original, "localized exclusive-open failure")
        pid, out, err = invoke(mio, work, ["run", "--record", source])
        default = f"runtime-{pid}.mttd"
        require(out == b"42\n" and err == (locales["en-US"]["trace.output"].replace("{0}", default) + "\n").encode(),
                "default output path or program stdout")
        lifetime(work / default)
        pid, out, err = invoke(mio, work, ["build", "--record", source, "-o", image])
        built_trace = work / f"runtime-{pid}.mttd"
        require(not (out or err) and not built_trace.exists() and run([image], work) == b"42\n", "default recorded build")
        lifetime(built_trace)
        before = set(work.iterdir())
        _, out, err = invoke(mio, work, ["build", "--record-memory", source, "-o", image])
        require(not (out or err) and run([image], work) == b"42\n" and set(work.iterdir()) == before,
                "anonymous build/run produced a trace or changed program output")
        argv = work / "args.mio"
        argv.write_text('yobu "kiso/os";\nkaku args = os.arguments();\nchant(args[1]);\nchant(args[2]);\nos.exit(7);\n')
        before = set(work.iterdir())
        _, out, err = invoke(mio, work, ["run", "--record-memory", argv, "--", "--record=literal", "--lang=arg"], 7)
        require(out == b"--record=literal\n--lang=arg\n" and not err and set(work.iterdir()) == before,
                "anonymous recording changed forwarded options, output, or files")
    print(f"Darwin native recorded build/run, exclusive output, and anonymous argv passed; signed image sha256={digest}")


if __name__ == "__main__":
    main()
