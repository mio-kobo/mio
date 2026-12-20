"""Run from the repository root with one or more native Mio CLI paths."""

import argparse
import hashlib
import random
import statistics
import subprocess
import tempfile
import time
from collections import defaultdict
from pathlib import Path


def fixture(root, count, steps):
    package = root / f"pkg{count}"
    package.mkdir()
    for i in range(count):
        source = (
            f"waza f{i}() -> int64 {{\n    kaku x = {i};\n"
            + "    x = x + 1;\n" * steps
            + "    kaesu x;\n}\n"
            + ("chant(f0());\n" if i == 0 else "")
        )
        (package / f"f{i}.mio").write_text(source, encoding="utf-8")
    return package


def measure(root, packages, compilers, repeats):
    samples = defaultdict(list)
    digests = {}
    output = root / "image"
    for rep in range(repeats):
        for package in packages:
            runs = [(cli, j) for j in (1, 2, 4, 8) for cli in compilers]
            random.Random(rep).shuffle(runs)
            for cli, jobs in runs:
                output.unlink(missing_ok=True)
                command = [cli, "build", package, "--bunko-root", "bunko",
                           "-j", str(jobs), "-o", output]
                start = time.perf_counter()
                subprocess.run(command, check=True)
                elapsed = (time.perf_counter() - start) * 1000
                digest = hashlib.sha256(output.read_bytes()).hexdigest()
                print(cli, rep, package, jobs, f"{elapsed:.2f}", digest, flush=True)
                if digests.setdefault(package, digest) != digest:
                    raise SystemExit(f"Output mismatch for {package}, {cli}, -j {jobs}")
                samples[package, cli, jobs].append(elapsed)
    print("Median ms per package and CLI (-j 1/2/4/8)")
    for package in packages:
        for cli in compilers:
            print(package, cli, *(round(statistics.median(samples[package, cli, j]), 2)
                                  for j in (1, 2, 4, 8)))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("compilers", nargs="+")
    parser.add_argument("--package", action="append", type=Path)
    parser.add_argument("--repeats", type=int, default=3)
    args = parser.parse_args()
    if args.repeats < 1:
        parser.error("--repeats must be positive")
    Path("build").mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(dir="build") as directory:
        root = Path(directory)
        packages = args.package or [fixture(root, 3, 3), fixture(root, 16, 700)]
        measure(root, packages, args.compilers, args.repeats)


if __name__ == "__main__":
    main()
