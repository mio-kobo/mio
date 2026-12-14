"""Exercise the public trace commands against independent V1 file bytes."""

import argparse
from collections import Counter
import hashlib
import json
import os
from pathlib import Path
import struct
import subprocess
import sys
import tempfile

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
from checks.verify import capture, vectors
from harness import ROOT
from header.verify import header, with_crc
from records.verify import offset, write_row

NAMES = ("", "PROCESS_START", "PROCESS_END", "GC_START", "GC_END", "GC_MARK_START", "GC_MARK_END",
         "GC_SWEEP_START", "GC_SWEEP_END", "SAFEPOINT_REQUEST", "SAFEPOINT_ENTER", "SAFEPOINT_EXIT",
         "ALLOC", "ALLOC_FAILURE", "ALLOCATOR_RECLAIM", "EPOCH_ENTER", "EPOCH_EXIT", "THREAD_CREATE",
         "THREAD_EXIT", "THREAD_PARK", "THREAD_UNPARK", "WAIT", "WAKE", "ALLOCATOR_EXPAND",
         "LOCK_ACQUIRE", "LOCK_RELEASE", "OUT_OF_MEMORY")
LANGUAGES = ("en-US", "zh-CN")
USAGE = "mio trace <inspect|stats|gc|scheduler|check|perfetto> <file>"


def require(ok, reason):
    if not ok:
        raise ValueError(reason)


def common(events, *, rings=1, ticks=0, status="complete", history="intact", dropped=0, missing=0, bad=0):
    return dict(status=status, format_version=1, runtime="2.2.0-dev", build="pure Mio Native AOT",
                platform="darwin-arm64", gc_stress=0, gc_observe=0, rings=rings, ring_capacity=512,
                tick_hz=24000000, events=events, dropped=dropped, history=history,
                missing_records=missing, invalid_records_or_metadata=bad, gc_ticks=ticks)


def report(output, fields, listing=()):
    lines = output.splitlines()
    expected = [f"{key}={value}" for key, value in fields.items()]
    actual = [line for line in lines if " stream=" not in line]
    require(sorted(actual) == sorted(expected), f"summary differs: {actual!r}, expected {expected!r}")
    require([line for line in lines if " stream=" in line] == list(listing), f"event listing differs: {lines!r}")


def event_line(name, slot, row):
    seq, ticks, actor, _, value, context, detail = row
    return f"{name} stream={slot} thread={actor} seq={seq} ticks={ticks} value={value} context={context} detail={detail}"


def mixed():
    main = [1, (9, 1, 0), (15, 1, 0), *((kind, 4, 0) for kind in (3, 5, 6, 7, 8, 14, 4)),
            (16, 1, 0), 23, 12, 2]
    worker = [17, 19, 21, 22, 20, 24, 25, 18]
    data = capture(main, worker)
    data[:128] = with_crc(header(rings=129, flags=3))
    write_row(data, 0, 12, (12, 10120, 0, 23, 131072, 0, 17))
    write_row(data, 1, 3, (3, 30, 1, 21, 2, 6, 0))
    rows = [(slot, struct.unpack_from("<7Q", data, offset(slot, seq))) for slot, stream in enumerate((main, worker))
            for seq in range(1, len(stream) + 1)]
    return data, rows


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mio", required=True, type=Path)
    mio = parser.parse_args().mio.resolve()
    locales = {lang: json.loads((ROOT / f"selfhost/i18n/locales/{lang}.json").read_text())["messages"] for lang in LANGUAGES}
    corpus, results = hashlib.sha256(), hashlib.sha256()
    cases = 0
    with tempfile.TemporaryDirectory(prefix="mio-trace-cli-") as tmp:
        work = Path(tmp)
        def cli(args, data=None, status=0, lang="en-US"):
            nonlocal cases
            if data is not None:
                (work / "sample.mttd").write_bytes(data)
            result = subprocess.run([mio, "--lang=" + lang, "--color=never", *args], cwd=work, capture_output=True,
                                    env={**os.environ, "COLUMNS": "100", "NO_COLOR": "1"}, timeout=15)
            require(result.returncode == status and not result.stderr, f"{args}: exit {result.returncode}, {result.stderr[:250]!r}")
            require(result.stdout.endswith(b"\n"), f"{args}: missing final newline")
            key = (" ".join([lang, *args]) + "\0").encode()
            corpus.update(key + struct.pack("<I", len(data or b"")) + (data or b""))
            results.update(key + bytes([status]) + result.stdout)
            cases += 1
            return result.stdout.decode()

        data, rows = mixed()
        base = common(len(rows), rings=129, ticks=60)
        base.update(gc_stress=1, gc_observe=1)
        counts = Counter(row[3] for _, row in rows)
        for mode in ("inspect", "stats", "gc", "scheduler", "check"):
            fields = base.copy()
            listing = []
            if mode == "stats":
                fields.update((NAMES[i], counts[i]) for i in range(1, len(NAMES)))
            if mode in ("gc", "scheduler"):
                kinds = {3, 4, 5, 6, 7, 8, 9, 10, 11, 14, 15, 16, 23, 26} if mode == "gc" else {17, 18, 19, 20, 21, 22, 24, 25}
                listing = [event_line(NAMES[r[3]], slot, r) for slot, r in rows if r[3] in kinds]
            if mode == "check":
                fields.update(confirmed=0, possible=0, insufficient=0, coverage=locales["en-US"]["trace.coverage"])
            report(cli(["trace", mode, "sample.mttd"], data), fields, listing)

        cmd = ["trace", "perfetto", "sample.mttd"]
        exported = json.loads(cli(cmd, data))
        require(exported["displayTimeUnit"] == "ns" and exported["metadata"]["events"] == len(rows),
                "Perfetto export metadata differs from the input")
        events = exported["traceEvents"]
        slices = {event["name"]: event for event in events if event["ph"] == "X"}
        require(slices["GC"]["dur"] == 2.5 and slices["Thread Park"]["tid"] != slices["GC"]["tid"],
                "expected correctly scaled GC and park slices on separate tracks")
        target = work / "trace.json"
        target.write_text("old output")
        completed = subprocess.run([mio, *cmd, "-o", target], cwd=work, capture_output=True, timeout=15)
        require(completed.returncode == 0 and not completed.stdout and not completed.stderr and
                json.loads(target.read_bytes()) == exported, "file export differs from standard output")
        failed = subprocess.run([mio, *cmd, "-o", work / "absent-dir" / "trace.json"],
                                cwd=work, capture_output=True, timeout=15)
        require(failed.returncode == 1 and not failed.stdout and b"E_IO" in failed.stderr,
                "could not diagnose a file write failure")
        failed = subprocess.run([mio, *cmd, "-o", "sample.mttd"], cwd=work, capture_output=True, timeout=15)
        require(failed.returncode == 1 and (work / "sample.mttd").read_bytes() == data,
                "explicitly reusing the input path must preserve the trace")

        samples = {name: blob for name, blob, _ in vectors() if name in {
            "missing-tail-rows", "overwritten-lock-acquire", "corrupt-mid-cycle", "request-absent",
            "acknowledged-across-two-epochs", "mismatched-park-epoch"}}
        for name, status, history in [("missing-tail-rows", "incomplete", "partial"),
                                      ("overwritten-lock-acquire", "complete", "lossy")]:
            metadata = json.loads(cli(cmd, samples[name]))["metadata"]
            require(metadata["status"] == status and metadata["history"] == history,
                    f"{name}: wrong Perfetto metadata")
        (work / "sample.mttd").write_bytes(samples["corrupt-mid-cycle"])
        failed = subprocess.run([mio, *cmd, "-o", target], cwd=work, capture_output=True, timeout=15)
        require(failed.returncode == 1 and not failed.stdout and b"E_TRACE" in failed.stderr and
                json.loads(target.read_bytes()) == exported, "corrupt trace changed the existing output")

        for name, status, fields in [
            ("missing-tail-rows", 1, common(2, status="incomplete", history="partial", missing=2)),
            ("overwritten-lock-acquire", 0, common(512, history="lossy", dropped=2)),
            ("corrupt-mid-cycle", 1, common(8, status="corrupt", history="partial", bad=1))]:
            report(cli(["trace", "inspect", "sample.mttd"], samples[name], status), fields)
        for name, status in [("acknowledged-across-two-epochs", 0), ("mismatched-park-epoch", 1)]:
            fields = common(12, rings=129)
            fields.update(confirmed=status, possible=0, insufficient=0, coverage=locales["en-US"]["trace.coverage"])
            violations = [event_line("confirmed_transition", 1, (3, 30, 1, 11, 11, 2, 0))] if status else []
            report(cli(["trace", "check", "sample.mttd"], samples[name], status), fields, violations)

        fields = common(6, rings=129)
        fields.update(confirmed=1, possible=0, insufficient=0, invalid_safepoint_epoch=1, coverage=locales["en-US"]["trace.coverage"])
        report(cli(["trace", "check", "sample.mttd"], samples["request-absent"], 1), fields)

        for lang in LANGUAGES:
            tr = locales[lang]
            help_text = cli(["help", "trace"], lang=lang)
            require(USAGE in help_text and tr["trace.command_help"] in help_text, f"{lang}: missing trace help")
            require("mio trace perfetto <input.mttd> [-o <output.json>]" in help_text,
                    f"{lang}: missing Perfetto syntax")
            menu = cli(["--help"], lang=lang)
            require("trace" in menu and tr["trace.command_help"] in menu, f"{lang}: missing trace menu entry")
            for args in (["trace"], ["trace", "--help"], ["trace", "bad", "sample.mttd"], ["trace", "stats", "x", "y"], [*cmd, "-o"], [*cmd, "--output", "out"]):
                require(cli(args, status=2, lang=lang) == help_text, f"{args}: expected localized command help")
            for blob, path, prefix, key in [(None, "absent.mttd", "", "trace.open_failed"),
                                           (b"MI", "sample.mttd", "status=incomplete\n", "trace.truncated_header"),
                                           (data[:8] + struct.pack("<Q", 2) + data[16:128], "sample.mttd", "", "trace.unknown_version"),
                                           (capture([1, 2]) + b"x", "sample.mttd", "status=corrupt\n", "trace.trailing_bytes"),
                                           (bytes(128), "sample.mttd", "status=corrupt\n", "trace.invalid_magic")]:
                got = cli(["trace", "inspect", path], blob, 1, lang)
                expected = prefix + "E_TRACE " + tr[key] + "\n"
                require(got == expected, f"{lang}: incorrect {key} diagnostic")
                failed = subprocess.run([mio, "--lang=" + lang, "trace", "perfetto", path],
                                        cwd=work, capture_output=True, timeout=15)
                require(failed.returncode == 1 and not failed.stdout and failed.stderr.decode() == expected,
                        f"{lang}: incorrect Perfetto {key} diagnostic")
            fields = common(2)
            fields.update(confirmed=0, possible=0, insufficient=0, coverage=tr["trace.coverage"])
            report(cli(["trace", "check", "sample.mttd"], capture([1, 2]), lang=lang), fields)
    print(f"cases={cases} corpus_sha256={corpus.hexdigest()} output_sha256={results.hexdigest()}")


if __name__ == "__main__":
    main()
