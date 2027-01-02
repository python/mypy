"""Throwaway benchmark: compare running tests with temporary files in two directories.

Both directories are measured several times on the same machine, in an alternating order,
so that differences between machines and gradual slowdowns mostly cancel out.

This file is also a pytest plugin that selects a fixed sample of tests.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import statistics
import subprocess
import sys
import tempfile
import time
import zlib

SUITES = ["mypy/test", "mypyc/test"]


# Pytest plugin


def pytest_collection_modifyitems(items: list) -> None:
    sample = int(os.environ["BENCH_SAMPLE"])
    items[:] = [item for item in items if zlib.crc32(item.nodeid.encode()) % sample == 0]


class Recorder:
    def __init__(self) -> None:
        self.duration = 0.0
        self.passed = 0

    def pytest_runtest_logreport(self, report) -> None:
        self.duration += report.duration
        self.passed += report.when == "call" and report.passed

    def pytest_sessionfinish(self) -> None:
        with open(os.environ["BENCH_OUT"], "w") as f:
            json.dump({"duration": self.duration, "passed": self.passed}, f)


def pytest_configure(config) -> None:
    if not hasattr(config, "workerinput"):
        config.pluginmanager.register(Recorder())


# Benchmark


def time_small_files(base: str, count: int) -> float:
    """Write (using a temporary file and a rename), read and delete small files."""
    root = tempfile.mkdtemp(prefix="bench-files-", dir=base)
    data = b"x" * 2000
    start = time.perf_counter()
    for i in range(count):
        path = os.path.join(root, f"f{i}")
        with open(path + ".tmp", "wb") as f:
            f.write(data)
        os.replace(path + ".tmp", path)
    for i in range(count):
        with open(os.path.join(root, f"f{i}"), "rb") as f:
            f.read()
    shutil.rmtree(root)
    return time.perf_counter() - start


def time_directories(base: str, count: int) -> float:
    """Create and remove small directory trees, similar to what each test case does."""
    start = time.perf_counter()
    for _ in range(count):
        root = tempfile.mkdtemp(prefix="bench-dirs-", dir=base)
        os.makedirs(os.path.join(root, "tmp", "pkg"))
        with open(os.path.join(root, "tmp", "main.py"), "wb") as f:
            f.write(b"x = 1\n")
        shutil.rmtree(root)
    return time.perf_counter() - start


def time_tests(base: str, suite: str, sample: int, workers: int) -> tuple[float, float, int]:
    """Return wall time, total time spent in tests and the number of passed tests."""
    temp = tempfile.mkdtemp(prefix="bench-tests-", dir=base)
    fd, out = tempfile.mkstemp(prefix="bench-out-")
    os.close(fd)
    env = dict(os.environ, TEMP=temp, TMP=temp, TMPDIR=temp, BENCH_OUT=out)
    env["BENCH_SAMPLE"] = str(sample)
    env["PYTHONPATH"] = os.path.dirname(os.path.abspath(__file__))
    cmd = [sys.executable, "-m", "pytest", "-q", "-p", "bench_temp_drive", "-n", str(workers)]
    start = time.perf_counter()
    proc = subprocess.run(
        cmd + [suite], env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT
    )
    wall = time.perf_counter() - start
    if proc.returncode != 0:
        print(proc.stdout.decode("utf-8", "replace")[-20000:])
        sys.exit(f"Tests failed in {suite} (temp directory {temp})")
    with open(out) as f:
        result = json.load(f)
    os.remove(out)
    shutil.rmtree(temp, ignore_errors=True)
    return wall, result["duration"], result["passed"]


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("dirs", nargs=2, help="baseline and alternative temp directories")
    parser.add_argument("--order", type=int, default=1, help="if even, start with the second")
    parser.add_argument("--sample", type=int, default=10, help="run 1 in N tests")
    parser.add_argument("--pairs", type=int, default=3, help="times to measure each directory")
    parser.add_argument("--files", type=int, default=3000)
    parser.add_argument("--directories", type=int, default=1000)
    parser.add_argument("-n", "--workers", type=int, default=4)
    args = parser.parse_args()
    sys.stdout.reconfigure(errors="replace")

    dirs = [os.path.abspath(d) for d in args.dirs]
    print("Directories:", dirs, flush=True)

    # The first run is slower, since it fills various caches.
    for suite in SUITES:
        wall, _, passed = time_tests(dirs[0], suite, args.sample, args.workers)
        print(f"warm-up {suite}: {wall:.1f}s, {passed} passed", flush=True)
    for d in dirs:
        time_small_files(d, args.files)
        time_directories(d, args.directories)

    times: dict[str, tuple[list[float], list[float]]] = {}
    for pair in range(args.pairs):
        first = (args.order + pair) % 2 == 0
        for i in (int(first), int(not first)):
            results = {
                "small files": time_small_files(dirs[i], args.files),
                "directories": time_directories(dirs[i], args.directories),
            }
            for suite in SUITES:
                wall, duration, _ = time_tests(dirs[i], suite, args.sample, args.workers)
                results[f"{suite}, wall"] = wall
                results[f"{suite}, total in tests"] = duration
            for name, value in results.items():
                times.setdefault(name, ([], []))[i].append(value)
            line = ", ".join(f"{k}: {v:.1f}s" for k, v in results.items())
            print(f"{dirs[i]}: {line}", flush=True)

    lines = [f"| | {dirs[0]} | {dirs[1]} | change |", "|---|---|---|---|"]
    for name, (a, b) in times.items():
        mean_a, mean_b = statistics.mean(a), statistics.mean(b)
        cells = [f"{m:.1f}s ({min(v):.1f}-{max(v):.1f})" for m, v in ((mean_a, a), (mean_b, b))]
        lines.append(f"| {name} | {cells[0]} | {cells[1]} | {mean_b / mean_a - 1:+.1%} |")
    summary = "\n".join(lines)
    print(summary)
    if "GITHUB_STEP_SUMMARY" in os.environ:
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as f:
            f.write(summary + "\n")


if __name__ == "__main__":
    main()
