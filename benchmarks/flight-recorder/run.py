#!/usr/bin/env python3
"""Compare baseline, disabled, RAM-only and persisted Darwin ARM64 images."""

import argparse
import json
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


def median(runs, field):
    return statistics.median(run[field] for run in runs)


def compile_image(cli, source, image, flags):
    subprocess.run([cli, "build", "--bunko-root", ROOT / "bunko", source, "-o", image, *flags],
                   cwd=ROOT, check=True, capture_output=True, timeout=90)


def workload(mio, baseline, work, name, source_text, repeat):
    source = work / f"{name}.mio"
    source.write_text(source_text)
    trace = work / f"{name}.mttd"
    samples = {mode: [] for mode in MODES}
    images = {}
    observed = {}
    digests = {}
    for mode in MODES:
        flags = {"memory": ["--record-memory"], "persistent": [f"--record={trace}"]}.get(mode, [])
        cli = baseline if mode == "baseline" else mio
        images[mode] = work / f"{name}-{mode}"
        observed[mode] = work / f"{name}-{mode}-observe"
        compile_image(cli, source, images[mode], flags)
        compile_image(cli, source, observed[mode], [*flags, "--observe"])
        digests[mode] = sha256(images[mode])
    assert digests["baseline"] == digests["disabled"], digests

    def measure(image, mode, *, trace_stats):
        outcome = run_once(image, budget=30)
        assert outcome["exit"] == 0 and not outcome["timed_out"], (name, mode, outcome)
        output = outcome["stdout"].strip()
        if name == "single":
            assert output == "2000001000000", output
        else:
            label, millis, operations = output.split(",")
            assert label == "alloc_4" and millis.isdigit() and operations == "8000000", output
        if mode == "persistent":
            if trace_stats:
                raw = subprocess.run([mio, "trace", "stats", trace], text=True, capture_output=True,
                                     check=True, timeout=20).stdout
                stats = dict(line.split("=", 1) for line in raw.splitlines())
                assert stats["status"] == "complete" and stats["invalid_records_or_metadata"] == "0"
                outcome.update(trace_bytes=trace.stat().st_size, retained=int(stats["events"]),
                               dropped=int(stats["dropped"]), recorded_gc_ticks=int(stats["gc_ticks"]))
            trace.unlink()
        return outcome

    for index in range(repeat):
        # Rotate the run order between repeats to reduce warmup/thermal bias.
        for mode in MODES[index % len(MODES):] + MODES[:index % len(MODES)]:
            samples[mode].append(measure(images[mode], mode, trace_stats=True))
    gc_observations = {}
    for mode in MODES:
        result = measure(observed[mode], mode, trace_stats=False)
        telemetry = parse_observation(result["stderr_full"])
        gc_observations[mode] = {key: telemetry["gc." + key] for key in
                                 ("minor_gc_total_ticks", "major_gc_total_ticks", "gc_count", "timer_frequency_hz")}
    baseline_cpu = median(samples["disabled"], "user_s") + median(samples["disabled"], "system_s")
    summary = {}
    for mode in MODES:
        runs = samples[mode]
        cpu = median(runs, "user_s") + median(runs, "system_s")
        row = dict(wall_s=median(runs, "wall_s"), cpu_s=round(cpu, 4),
                   cpu_delta_s=round(cpu - baseline_cpu, 4), maxrss_bytes=median(runs, "maxrss_bytes"),
                   gc_observation=gc_observations[mode])
        if mode == "persistent":
            for field in ("trace_bytes", "retained", "dropped", "recorded_gc_ticks"):
                row[field] = median(runs, field)
            row["events_per_second"] = round(statistics.median((r["retained"] + r["dropped"]) / r["wall_s"] for r in runs))
        summary[mode] = row
    return dict(images=digests, summary=summary, runs=samples)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--mio", type=Path, required=True)
    parser.add_argument("--baseline-mio", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--repeat", type=int, choices=range(3, 10), default=5)
    args = parser.parse_args()
    assert host_target() == "darwin-arm64", "Darwin ARM64 required"
    source = (ROOT / "benchmarks/threads/efficiency.mio").read_text()
    before, marker, after = source.rpartition("\nrun();\n")
    assert marker and not after
    with tempfile.TemporaryDirectory(prefix="mio-flight-bench-") as tmp:
        work = Path(tmp)
        mio, baseline = args.mio.resolve(), args.baseline_mio.resolve()
        report = dict(host=host_target(), repeat=args.repeat,
                      single=workload(mio, baseline, work, "single", SINGLE, args.repeat),
                      workers=workload(mio, baseline, work, "workers", before + "\nalloc_scale(4);\n", args.repeat))
    args.output.write_text(json.dumps(report, indent=2) + "\n")
    print(json.dumps({name: report[name]["summary"] for name in ("single", "workers")}, indent=2))


if __name__ == "__main__":
    main()
