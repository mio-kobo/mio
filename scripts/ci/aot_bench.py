#!/usr/bin/env python3
"""Measure ordinary native executables on Darwin ARM64 or Linux AMD64."""

import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import platform
import signal
import statistics
import subprocess
import time

ROOT = Path(__file__).resolve().parents[2]
TARGETS = {("Darwin", "arm64"): "darwin-arm64", ("Linux", "x86_64"): "linux-amd64"}


def sha256(path):
    with path.open("rb") as source:
        digest = hashlib.sha256()
        for block in iter(lambda: source.read(1 << 20), b""):
            digest.update(block)
        return digest.hexdigest()


def measure(argv, log, timeout):
    timed_out = False

    def kill_on_timeout(_signum, _frame):
        nonlocal timed_out
        timed_out = True
        try:
            os.killpg(child.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass

    stdout = log.with_suffix(".stdout")
    stderr = log.with_suffix(".stderr")
    rss_report = log.with_suffix(".rss")
    # Linux can carry the Python parent's high-water RSS through fork/exec.
    # GNU time forks from a small process and reports the executed image.
    linux = platform.system() == "Linux"
    launcher = ["/usr/bin/time", "-q", "-f", "%M", "-o", rss_report, *argv] if linux else argv
    with stdout.open("xb") as out, stderr.open("xb") as err:
        handler = signal.signal(signal.SIGALRM, kill_on_timeout)
        start = time.monotonic_ns()
        try:
            with subprocess.Popen(launcher, cwd=ROOT, stdout=out, stderr=err, start_new_session=True) as child:
                signal.setitimer(signal.ITIMER_REAL, timeout)
                try:
                    _, status, usage = os.wait4(child.pid, 0)
                    child.returncode = os.waitstatus_to_exitcode(status)
                finally:
                    signal.setitimer(signal.ITIMER_REAL, 0)
                wall = time.monotonic_ns() - start
        finally:
            signal.signal(signal.SIGALRM, handler)
    rss_bytes = usage.ru_maxrss
    if linux:
        rss_bytes = None if timed_out else int(rss_report.read_text().strip()) * 1024
    return dict(argv=list(map(str, argv)), launcher=list(map(str, launcher)),
                wall_ns=wall, user_seconds=usage.ru_utime,
                system_seconds=usage.ru_stime, peak_rss_bytes=rss_bytes, exit=child.returncode,
                timed_out=timed_out, stdout=stdout.name, stderr=stderr.name)


def summarize(rows):
    walls = [row["wall_ns"] for row in rows]
    summary = dict(median_wall_ns=statistics.median(walls),
                   median_cpu_seconds=statistics.median(
                       row["user_seconds"] + row["system_seconds"] for row in rows),
                   max_peak_rss_bytes=max(row["peak_rss_bytes"] for row in rows))
    if len(walls) >= 2:
        p10, *_middle, p90 = statistics.quantiles(walls, n=10, method="inclusive")
        summary.update(p10_wall_ns=p10, p90_wall_ns=p90)
    return summary


def benchmark(args, target, report):
    compilers = {"baseline": args.mio.resolve(strict=True)}
    compiler_revisions = {"baseline": args.mio_revision}
    if args.candidate_mio:
        compilers["candidate"] = args.candidate_mio.resolve(strict=True)
        compiler_revisions["candidate"] = args.candidate_revision
    report["compilers"] = {label: dict(path=str(path), sha256=sha256(path), source_commit=compiler_revisions[label])
                           for label, path in compilers.items()}
    source = args.source.resolve(strict=True)
    expected = source.with_suffix(".expected").read_bytes()
    report.update(source=str(source), input_sha256=sha256(source),
                  expected_stdout_sha256=hashlib.sha256(expected).hexdigest(),
                  warmups=args.warmups, samples=args.samples, build_samples=args.build_samples,
                  timeout_seconds=args.timeout, mode="ordinary", cwd=str(ROOT))
    runs = report["runs"]
    images = {}
    for index in range(args.build_samples):
        labels = list(compilers)[::(-1 if index % 2 else 1)]
        for label in labels:
            image = args.output / (label + "-image-" + str(index))
            cmd = [compilers[label], "build", source, "--target=" + target, "-o", image]
            row = measure(cmd, args.output / (label + "-build-" + str(index)), args.timeout)
            row.update(label=label, phase="build", ordinal=index)
            runs.append(row)
            if row["timed_out"] or row["exit"] != 0 or not image.is_file():
                raise RuntimeError("build failed: " + row["stderr"])
            row.update(binary_sha256=sha256(image), binary_size_bytes=image.stat().st_size)
            if label in images and row["binary_sha256"] != images[label][1]:
                raise RuntimeError("repeated compilation produced different image bytes: " + label)
            images[label] = (image, row["binary_sha256"])

    for phase, count in (("warmup", args.warmups), ("run", args.samples)):
        for index in range(count):
            labels = list(compilers)[::(-1 if index % 2 else 1)]
            for label in labels:
                image, image_hash = images[label]
                row = measure([image], args.output / (label + "-" + phase + "-" + str(index)), args.timeout)
                row.update(label=label, phase=phase, ordinal=index, binary_sha256=image_hash,
                           stdout_matches=(args.output / row["stdout"]).read_bytes() == expected)
                runs.append(row)
                if row["timed_out"] or row["exit"] != 0 or not row["stdout_matches"]:
                    raise RuntimeError("execution failed the output/exit check: " + row["stdout"])

    report["summary"] = {label: {
        phase: summarize([row for row in runs if row["label"] == label and row["phase"] == phase])
        for phase in ("build", "run")} for label in compilers}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mio", type=Path, required=True)
    parser.add_argument("--mio-revision", help="source commit of the baseline compiler")
    parser.add_argument("--candidate-mio", type=Path)
    parser.add_argument("--candidate-revision", help="source commit of the candidate compiler")
    parser.add_argument("--source", type=Path, required=True, help="Mio fixture with a sibling .expected stdout file")
    parser.add_argument("--output", type=Path, required=True, help="new evidence directory")
    parser.add_argument("--warmups", type=int, default=2)
    parser.add_argument("--samples", type=int, default=15)
    parser.add_argument("--build-samples", type=int, default=3)
    parser.add_argument("--timeout", type=int, default=90)
    args = parser.parse_args()
    target = TARGETS.get((platform.system(), platform.machine()))
    if target is None:
        parser.error("run on a primary native benchmark host")
    if args.warmups < 0 or min(args.samples, args.build_samples, args.timeout) < 1:
        parser.error("samples, build-samples and timeout must be positive; warmups cannot be negative")
    args.output = args.output.resolve()
    args.output.mkdir(parents=True)
    revision = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
    report = dict(schema_version=1, source_commit=revision, target=target,
                  timestamp=datetime.now(timezone.utc).isoformat(), host=platform.platform(),
                  status="FAIL", runs=[])
    try:
        benchmark(args, target, report)
        report["status"] = "PASS"
    except (OSError, ValueError, RuntimeError) as error:
        report["error"] = str(error)
        print(error, flush=True)
    finally:
        path = args.output / "report.json"
        path.write_text(json.dumps(report, indent=2) + "\n")
        print(path, flush=True)
    return int(report["status"] != "PASS")


if __name__ == "__main__":
    raise SystemExit(main())
