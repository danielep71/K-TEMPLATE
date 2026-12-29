#!/usr/bin/env python3
"""Run the unit tests as python -m unittest discover -s tests -v does, one module per process.

The tests check of Repository integrity spent most of its time running about a
thousand tests one after another on a runner with several CPUs. This runs the
same tests, every one of them, in parallel: it collects their ids first, as
discovery does, then runs each test module in its own process with up to
--workers processes at once (by default one per CPU), the largest modules
first. Each process discovers its module with the same start and top-level
directory as python -m unittest discover -s <start>, runs it with unittest's
own text runner at verbosity 2, and records the id of each test it starts and
each class or module that unittest skipped as a whole, when its setUpClass or
setUpModule raises SkipTest. A test sees the same sys.path, working directory
and environment as under discovery.

It fails, exiting 1, when:

- a test fails or errors, a setUpClass or setUpModule fails, or a test module
  cannot be imported;
- a module's process exits non-zero, or leaves no record of what it ran;
- a collected test neither ran nor belongs to a class or module skipped as a
  whole, or a test ran that discovery did not collect, so a test that was
  never run cannot pass unnoticed;
- discovery cannot run; or
- discovery collects no test at all, which exits 5, as python -m unittest
  does from Python 3.12.

The output holds each module's output in name order, whatever order the
modules finished in, then one summary line. With --workers 1 the modules run
one after another. It writes only temporary files, and changes no file of the
repository.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import json
import os
import re
import subprocess
import sys
import tempfile
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

NO_TESTS = 5
# The description unittest gives a class or module that it skips as a whole.
SCOPE = re.compile(r"^(?:setUpClass|setUpModule) \(([\w.]+)\)$")

# Shared by both scripts: a test's id, or the module name for a module that
# cannot be imported, which discovery reports as a test of its own.
TEST_ID = """\
def test_id(test):
    if type(test).__name__ == "_FailedTest":
        return test._testMethodName
    return test.id()
"""
# Collects the test ids as python -m unittest discover -s <start> does,
# without running them, and writes them as JSON to the file it names.
COLLECT = TEST_ID + """\
import json, sys, unittest
ids = []
def walk(suite):
    for test in suite:
        if isinstance(test, unittest.TestSuite):
            walk(test)
        else:
            ids.append(test_id(test))
walk(unittest.TestLoader().discover(sys.argv[1]))
with open(sys.argv[2], "w", encoding="utf-8") as handle:
    json.dump(ids, handle)
"""
# Runs the tests of one module as discovery would, and writes the ids it
# started and the descriptions of the classes and modules skipped as a whole.
RUN = TEST_ID + """\
import json, sys, unittest
start, pattern, record = sys.argv[1:4]
started = []
class Result(unittest.TextTestResult):
    def startTest(self, test):
        super().startTest(test)
        started.append(test_id(test))
suite = unittest.TestLoader().discover(start, pattern=pattern)
result = unittest.TextTestRunner(verbosity=2, resultclass=Result).run(suite)
skipped = [str(test) for test, _ in result.skipped if type(test).__name__ == "_ErrorHolder"]
with open(record, "w", encoding="utf-8") as handle:
    json.dump({"started": started, "skipped_scopes": skipped}, handle)
sys.exit(0 if result.wasSuccessful() else 1)
"""


class CollectionError(Exception):
    """Discovery could not run, so the tests to expect are unknown."""


@dataclass(frozen=True)
class Outcome:
    """What one module's process printed, returned and recorded."""

    module: str
    code: int
    output: str
    # None when the process left no readable record.
    started: tuple[str, ...] | None = None
    skipped_scopes: tuple[str, ...] = ()


def module_of(test_id: str) -> str:
    return test_id.split(".")[0]


def collect(start: Path, root: Path) -> list[str]:
    """The ids of the tests that discovery collects under ``start``.

    Discovery runs in its own process, so that this one imports no test module."""
    with tempfile.TemporaryDirectory(prefix="run-tests-") as folder:
        record = Path(folder) / "collected.json"
        completed = subprocess.run([sys.executable, "-c", COLLECT, str(start), str(record)],
                                   cwd=root, capture_output=True, text=True, check=False)
        try:
            ids = json.loads(record.read_text(encoding="utf-8"))
        except (OSError, ValueError) as error:
            raise CollectionError(f"discovery failed with exit code {completed.returncode}: "
                                  f"{(completed.stderr or completed.stdout).strip()}") from error
    if completed.returncode != 0 or not isinstance(ids, list):
        raise CollectionError(f"discovery failed with exit code {completed.returncode}")
    return [str(test_id) for test_id in ids]


def run_module(module: str, start: Path, root: Path) -> Outcome:
    with tempfile.TemporaryDirectory(prefix="run-tests-") as folder:
        record = Path(folder) / "record.json"
        command = [sys.executable, "-c", RUN, str(start), f"{module}.py", str(record)]
        try:
            completed = subprocess.run(command, cwd=root, capture_output=True, text=True,
                                       check=False)
        except OSError as error:
            return Outcome(module, 1, f"{module}: cannot run: {error}\n")
        output = completed.stdout + completed.stderr
        try:
            data = json.loads(record.read_text(encoding="utf-8"))
            started = tuple(str(test_id) for test_id in data["started"])
            scopes = tuple(str(scope) for scope in data["skipped_scopes"])
        except (OSError, ValueError, KeyError, TypeError):
            return Outcome(module, completed.returncode, output)
    return Outcome(module, completed.returncode, output, started, scopes)


def problems(collected: Sequence[str], outcomes: Sequence[Outcome]) -> list[str]:
    found = []
    expected: dict[str, set[str]] = {}
    for test_id in collected:
        expected.setdefault(module_of(test_id), set()).add(test_id)
    for outcome in outcomes:
        wanted = expected.get(outcome.module, set())
        if outcome.started is None:
            found.append(f"{outcome.module}: the process left no record of the tests it ran")
        else:
            started = set(outcome.started)
            # A class or module skipped as a whole accounts for every test in it.
            prefixes = tuple(match[1] + "." for scope in outcome.skipped_scopes
                             if (match := SCOPE.match(scope)))
            missing = sorted(test_id for test_id in wanted - started
                             if not test_id.startswith(prefixes))
            extra = sorted(started - wanted)
            if missing:
                found.append(f"{outcome.module}: {len(missing)} collected test(s) did not run, "
                             f"such as {missing[0]}")
            if extra:
                found.append(f"{outcome.module}: {len(extra)} test(s) ran that discovery did "
                             f"not collect, such as {extra[0]}")
        if outcome.code != 0:
            found.append(f"{outcome.module}: exit code {outcome.code}")
    return found


def run(start: Path, root: Path, workers: int) -> int:
    try:
        collected = collect(start, root)
    except CollectionError as error:
        print(f"run-tests: FAIL: {error}")
        return 1
    if not collected:
        print(f"run-tests: no test found under {start}")
        return NO_TESTS
    modules = sorted({module_of(test_id) for test_id in collected})

    def size(name: str) -> int:
        path = start / f"{name}.py"
        return path.stat().st_size if path.is_file() else 0

    # The largest modules first, so that none starts last and finishes alone.
    order = sorted(modules, key=lambda name: (-size(name), name))
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
        futures = {name: pool.submit(run_module, name, start, root) for name in order}
        outcomes = [futures[name].result() for name in modules]
    for outcome in outcomes:
        print(f"===== {outcome.module} =====")
        print(outcome.output.rstrip())
    found = problems(collected, outcomes)
    started = sum(len(outcome.started or ()) for outcome in outcomes)
    scopes = sum(len(outcome.skipped_scopes) for outcome in outcomes)
    for problem in found:
        print(f"run-tests: FAIL: {problem}")
    print(f"run-tests: {'FAIL' if found else 'PASS'} ({started} of {len(collected)} collected "
          f"test(s) ran, {scopes} class(es) or module(s) skipped as a whole, in "
          f"{len(modules)} module(s) with {workers} worker(s))")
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
