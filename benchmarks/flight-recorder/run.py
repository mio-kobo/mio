#!/usr/bin/env python3
"""Measure ordinary and recorded Darwin ARM64 images with per-process wait4 data."""

import argparse
import json
import os
import platform
import statistics
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts/ci"))
from thread_bench import host_target, parse_observation, run_once, sha256

MODES = ("baseline", "disabled", "memory", "persistent")
SINGLE = """
kaku i = 0; kaku total = 0;
aida (i < 2000000) { kaku cell = [i, i + 1]; total = total + cell[1]; i = i + 1; }
chant(total);
"""


def checked(argv, timeout):
    result = subprocess.run(argv, cwd=ROOT, capture_output=True, text=True, timeout=timeout)
    if result.returncode:
        raise RuntimeError(f"{argv} exited {result.returncode}: {(result.stderr or result.stdout)[-2000:]}")
    return result.stdout


def workload(result, mio, baseline, work, name, source_text, repeat):
    source = work / f"{name}.mio"
    source.write_text(source_text)
    result["source_sha256"] = sha256(source)
    trace = work / f"{name}.mttd"
    images = {}
    runs = result["runs"] = {mode: [] for mode in MODES}
    warmups = result["warmups"] = {}
    observed = result["observed"] = {}
    digests = result["images"] = {}
    for mode in MODES:
        flags = {"memory": ["--record-memory"], "persistent": [f"--record={trace}"]}.get(mode, [])
        cli = baseline if mode == "baseline" else mio
        for observe in (False, True):
            suffix = "-observe" if observe else ""
            image = images[mode, observe] = work / f"{name}-{mode}{suffix}"
            checked([cli, "build", "--bunko-root", ROOT / "bunko", source, "-o", image,
                     *flags, *(["--observe"] if observe else [])], 90)
            digests[mode + suffix] = sha256(image)
    if digests["disabled"] != digests["baseline"]:
        raise ValueError(f"{name}: ordinary image hashes differ")

    def measure(mode, observe, sample):
        run = run_once(images[mode, observe], budget=30)
        stderr = run.pop("stderr_full")
        sample.update(run, cpu_s=round(run["user_s"] + run["system_s"], 3))
        if run["exit"] != 0 or run["timed_out"]:
            raise ValueError(f"{name}/{mode}: exit {run['exit']}, timed_out={run['timed_out']}")
        output = run["stdout"].strip()
        if name == "single":
            valid = output == "2000001000000"
        else:
            parts = output.split(",")
            valid = len(parts) == 3 and parts[0] == "alloc_4" and parts[1].isdigit() and parts[2] == "8000000"
        if not valid:
            raise ValueError(f"{name}/{mode}: unexpected workload output {output!r}")
        if observe:
            counters = parse_observation(stderr)
            sample["gc"] = {key: counters["gc." + key] for key in
                            ("minor_gc_total_ticks", "major_gc_total_ticks", "gc_count", "timer_frequency_hz")}
        if mode == "persistent":
            raw = checked([mio, "trace", "stats", trace], 20)
            stats = dict(line.split("=", 1) for line in raw.splitlines() if "=" in line)
            if stats["status"] != "complete" or int(stats["invalid_records_or_metadata"]) or int(stats["missing_records"]):
                raise ValueError(f"{name}/{mode}: invalid trace statistics {stats}")
            sample.update(trace_bytes=trace.stat().st_size, retained=int(stats["events"]),
                          dropped=int(stats["dropped"]), recorded_gc_ticks=int(stats["gc_ticks"]))
            trace.unlink()

    for mode in MODES:
        warmups[mode] = {}
        measure(mode, False, warmups[mode])
    for iteration in range(repeat):
        offset = iteration % len(MODES)
        for position, mode in enumerate(MODES[offset:] + MODES[:offset]):
            sample = {"iteration": iteration + 1, "position": position + 1}
            runs[mode].append(sample)
            measure(mode, False, sample)
    for mode in MODES:
        observed[mode] = {}
        measure(mode, True, observed[mode])

    summary = result["summary"] = {}
    for mode, rows in runs.items():
        fields = ["wall_s", "cpu_s", "maxrss_bytes"]
        if mode == "persistent":
            fields += ["trace_bytes", "retained", "dropped", "recorded_gc_ticks"]
        medians = {f: statistics.median(r[f] for r in rows) for f in fields}
        summary[mode] = dict(**medians, gc_observation=observed[mode]["gc"],
                             wall_range_s=[min(r["wall_s"] for r in rows), max(r["wall_s"] for r in rows)])
        if mode == "persistent":
            summary[mode]["events_per_second"] = round(statistics.median((r["retained"] + r["dropped"]) / r["wall_s"] for r in rows))
    for row in summary.values():
        row["cpu_delta_s"] = round(row["cpu_s"] - summary["disabled"]["cpu_s"], 3)
        row["wall_change_pct_vs_disabled"] = round(100 * (row["wall_s"] / summary["disabled"]["wall_s"] - 1), 2)
    result["disabled_wall_change_pct_vs_baseline"] = round(100 * (summary["disabled"]["wall_s"] / summary["baseline"]["wall_s"] - 1), 2)
    result["disabled_retest_needed"] = summary["disabled"]["wall_s"] > 1.03 * summary["baseline"]["wall_s"]
    result["tail_wall_target_met"] = {mode: summary[mode]["wall_s"] <= 1.25 * summary["disabled"]["wall_s"]
                                      for mode in ("memory", "persistent")}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mio", type=Path, required=True)
    parser.add_argument("--baseline-mio", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--repeat", type=int, choices=range(5, 10), default=5)
    args = parser.parse_args()
    if host_target() != "darwin-arm64":
        parser.error("Darwin ARM64 required")
    mio, baseline = args.mio.resolve(), args.baseline_mio.resolve()
    report = {"status": "FAIL", "host": host_target(), "macos": platform.mac_ver()[0],
              "cpus": os.cpu_count(), "repeat": args.repeat, "warmups_per_mode": 1}
    try:
        report["cli_sha256"] = {"candidate": sha256(mio), "baseline": sha256(baseline)}
        if report["cli_sha256"]["baseline"] == report["cli_sha256"]["candidate"]:
            raise ValueError("supply distinct candidate and baseline compilers")
        report["hardware"] = {key: checked(["/usr/sbin/sysctl", "-n", key], 5).strip()
                              for key in ("machdep.cpu.brand_string", "hw.memsize")}
        source = (ROOT / "benchmarks/threads/efficiency.mio").read_text()
        before, marker, after = source.rpartition("\nrun();\n")
        if not marker or after:
            raise ValueError("efficiency.mio must end with a bare run() call")
        with tempfile.TemporaryDirectory(prefix="mio-flight-bench-") as tmp:
            for name, text in (("single", SINGLE), ("workers", before + "\nalloc_scale(4);\n")):
                report[name] = {}
                workload(report[name], mio, baseline, Path(tmp), name, text, args.repeat)
        report["status"] = "PASS"
    except (OSError, ValueError, RuntimeError, KeyError, subprocess.SubprocessError) as error:
        report["error"] = str(error)
    args.output.write_text(json.dumps(report, indent=2) + "\n")
    if report["status"] != "PASS":
        raise SystemExit(report["error"])
    print(json.dumps({name: report[name]["summary"] for name in ("single", "workers")}, indent=2))


if __name__ == "__main__":
    main()
