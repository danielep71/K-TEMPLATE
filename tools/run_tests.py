#!/usr/bin/env python3
"""Run the unit tests as python -m unittest discover -s tests -v does, one module per process.

The tests check of Repository integrity spent most of its time running about a
thousand tests one after another on a runner with several CPUs. This runs the
same tests, every one of them, in parallel: it collects them first, as
discovery does, then runs each test module in its own process,

    python -m unittest discover -s <start> -p <module>.py -v

with up to --workers processes at once (by default one per CPU), the largest
modules first. Each module runs exactly as discovery runs it, with the same
start and top-level directory, so a test sees the same sys.path, working
directory and environment.

It fails, exiting 1, when:

- a test fails or errors, or a test module cannot be imported;
- a module's process exits non-zero, or its output does not say how many
  tests it ran;
- the processes together ran a different number of tests than discovery
  collected, so a test that was never run cannot pass unnoticed; or
- discovery collects no test at all, which python -m unittest reports with
  exit code 5 from Python 3.12.

The output holds each module's output in name order, whatever order the
modules finished in, then one summary line. With --workers 1 the modules run
one after another. It never changes a file.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import json
import os
import re
import subprocess
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

# The summary line unittest prints after a run: "Ran 12 tests in 0.004s".
RAN = re.compile(r"^Ran (\d+) tests? in ", re.MULTILINE)
# The verdict line after it, when it has details: "OK (skipped=2)", "FAILED (errors=1)".
VERDICT = re.compile(r"^(?:OK|FAILED) \((.*)\)$", re.MULTILINE)
SKIPPED = re.compile(r"\bskipped=(\d+)")
NO_TESTS = 5


@dataclass(frozen=True)
class Outcome:
    """What one module's process printed and returned."""

    module: str
    code: int
    output: str

    @property
    def ran(self) -> int | None:
        found = RAN.findall(self.output)
        return int(found[-1]) if found else None

    @property
    def skipped(self) -> int:
        return sum(int(number) for details in VERDICT.findall(self.output)
                   for number in SKIPPED.findall(details))


# Collects the tests as python -m unittest discover -s <start> does, without
# running them, and prints each module with the number of tests it holds. A
# module that cannot be imported counts as one test, as discovery reports it.
COLLECT = """\
import json, sys, unittest
counts = {}
def walk(suite):
    for test in suite:
        if isinstance(test, unittest.TestSuite):
            walk(test)
        else:
            failed = type(test).__name__ == "_FailedTest"
            name = (test._testMethodName if failed else type(test).__module__).split(".")[0]
            counts[name] = counts.get(name, 0) + 1
walk(unittest.TestLoader().discover(sys.argv[1]))
print(json.dumps(counts))
"""


class CollectionError(Exception):
    """Discovery could not run, so the tests to expect are unknown."""


def collect(start: Path, root: Path | None = None) -> dict[str, int]:
    """Each module that discovery finds under ``start``, with the tests it collects.

    Discovery runs in its own process, so that this one imports no test module."""
    completed = subprocess.run([sys.executable, "-c", COLLECT, str(start)],
                               cwd=root or start.parent, capture_output=True, text=True,
                               check=False)
    try:
        counts = json.loads(completed.stdout.strip().splitlines()[-1])
    except (IndexError, ValueError) as error:
        raise CollectionError(f"discovery failed with exit code {completed.returncode}: "
                              f"{(completed.stderr or completed.stdout).strip()}") from error
    if completed.returncode != 0 or not isinstance(counts, dict):
        raise CollectionError(f"discovery failed with exit code {completed.returncode}")
    return {str(name): int(number) for name, number in counts.items()}


def run_module(module: str, start: Path, root: Path) -> Outcome:
    command = [sys.executable, "-m", "unittest", "discover", "-s", str(start),
               "-p", f"{module}.py", "-v"]
    try:
        completed = subprocess.run(command, cwd=root, capture_output=True, text=True,
                                   check=False)
    except OSError as error:
        return Outcome(module, 1, f"{module}: cannot run: {error}\n")
    return Outcome(module, completed.returncode, completed.stdout + completed.stderr)


def problems(counts: dict[str, int], outcomes: Sequence[Outcome]) -> list[str]:
    found = []
    for outcome in outcomes:
        if outcome.ran is None:
            found.append(f"{outcome.module}: the output does not say how many tests ran")
        elif outcome.ran != counts[outcome.module]:
            found.append(f"{outcome.module}: ran {outcome.ran} test(s), discovery collected "
                         f"{counts[outcome.module]}")
        if outcome.code != 0:
            found.append(f"{outcome.module}: exit code {outcome.code}")
    return found


def run(start: Path, root: Path, workers: int) -> int:
    try:
        counts = collect(start, root)
    except CollectionError as error:
        print(f"run-tests: FAIL: {error}")
        return 1
    if not counts:
        print(f"run-tests: no test found under {start}")
        return NO_TESTS
    # The largest modules first, so that none starts last and finishes alone.
    order = sorted(counts, key=lambda name: (-(start / f"{name}.py").stat().st_size
                                             if (start / f"{name}.py").is_file() else 0, name))
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
        futures = {name: pool.submit(run_module, name, start, root) for name in order}
        outcomes = [futures[name].result() for name in sorted(counts)]
    for outcome in outcomes:
        print(f"===== {outcome.module} =====")
        print(outcome.output.rstrip())
    found = problems(counts, outcomes)
    ran = sum(outcome.ran or 0 for outcome in outcomes)
    skipped = sum(outcome.skipped for outcome in outcomes)
    for problem in found:
        print(f"run-tests: FAIL: {problem}")
    print(f"run-tests: {'FAIL' if found else 'PASS'} (ran {ran} of {sum(counts.values())} "
          f"collected test(s), {skipped} skipped, in {len(counts)} module(s) with "
          f"{workers} worker(s))")
    return 1 if found else 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--start", type=Path, default=Path("tests"),
                        help="the directory discovery starts in (default: tests)")
    parser.add_argument("--root", type=Path, default=Path("."),
                        help="the working directory of each test process (default: .)")
    parser.add_argument("--workers", type=int, default=os.cpu_count() or 1,
                        help="the most module processes at once (default: one per CPU)")
    options = parser.parse_args(argv)
    if options.workers < 1:
        parser.error("--workers must be at least 1")
    root = options.root.resolve()
    return run(root / options.start, root, options.workers)


if __name__ == "__main__":
    raise SystemExit(main())
