"""Tests for tools/run_tests.py, the parallel runner of the tests check."""

from __future__ import annotations

import contextlib
import io
import re
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))

import run_tests  # noqa: E402
from run_tests import Outcome  # noqa: E402

PASSING = """\
import unittest


class Passing(unittest.TestCase):
    def test_one(self):
        self.assertTrue(True)

    def test_two(self):
        self.assertTrue(True)

    @unittest.skip("not here")
    def test_skipped(self):
        pass
"""
FAILING = PASSING.replace("def test_two(self):\n        self.assertTrue(True)",
                          "def test_two(self):\n        self.assertTrue(False)")


class RunTestsTest(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory(prefix="run-tests-")
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        (self.root / "tests").mkdir()

    def write(self, files: dict[str, str]) -> None:
        for name, source in files.items():
            (self.root / "tests" / name).write_text(textwrap.dedent(source), encoding="utf-8")

    def run_tests(self, workers: int = 4) -> tuple[int, str]:
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            code = run_tests.main(["--root", str(self.root), "--workers", str(workers)])
        return code, output.getvalue()

    def test_every_collected_test_runs_and_the_summary_counts_them(self) -> None:
        self.write({"test_a.py": PASSING, "test_b.py": PASSING})
        for workers in (1, 4):
            with self.subTest(workers=workers):
                code, output = self.run_tests(workers)
                self.assertEqual(code, 0, output)
                self.assertIn("run-tests: PASS (ran 6 of 6 collected test(s), 2 skipped, "
                              f"in 2 module(s) with {workers} worker(s))", output)

    def test_a_failing_test_fails_the_run(self) -> None:
        self.write({"test_a.py": PASSING, "test_b.py": FAILING})
        code, output = self.run_tests()
        self.assertEqual(code, 1)
        self.assertIn("run-tests: FAIL: test_b: exit code 1", output)
        self.assertNotIn("test_a: exit code", output)

    def test_a_module_that_cannot_be_imported_fails_the_run(self) -> None:
        self.write({"test_a.py": PASSING, "test_b.py": "import a_module_that_does_not_exist\n"})
        code, output = self.run_tests()
        self.assertEqual(code, 1)
        self.assertIn("a_module_that_does_not_exist", output)
        self.assertIn("run-tests: FAIL: test_b: exit code 1", output)

    def test_a_run_that_finds_no_test_fails(self) -> None:
        self.write({"helper.py": PASSING, "test_empty.py": ""})
        code, output = self.run_tests()
        self.assertEqual(code, run_tests.NO_TESTS)
        self.assertIn("run-tests: no test found", output)

    def test_the_output_follows_the_module_names_whatever_finishes_first(self) -> None:
        slow = PASSING.replace("self.assertTrue(True)\n\n    def test_two",
                               "__import__('time').sleep(1)\n\n    def test_two", 1)
        self.write({"test_a.py": slow, "test_b.py": PASSING, "test_c.py": PASSING})
        code, output = self.run_tests()
        self.assertEqual(code, 0, output)
        self.assertEqual(re.findall(r"^===== (\w+) =====$", output, re.MULTILINE),
                         ["test_a", "test_b", "test_c"])

    def test_a_module_that_runs_fewer_tests_than_discovery_collected_fails(self) -> None:
        counts = {"test_a": 3, "test_b": 2}
        outcomes = [Outcome("test_a", 0, "Ran 3 tests in 0.1s\n\nOK\n"),
                    Outcome("test_b", 0, "Ran 1 test in 0.1s\n\nOK\n")]
        self.assertEqual(run_tests.problems(counts, outcomes),
                         ["test_b: ran 1 test(s), discovery collected 2"])

    def test_a_module_whose_output_hides_the_count_or_whose_process_fails_fails(self) -> None:
        counts = {"test_a": 1, "test_b": 1}
        outcomes = [Outcome("test_a", 0, "killed\n"),
                    Outcome("test_b", -9, "Ran 1 test in 0.1s\n\nOK\n")]
        self.assertEqual(run_tests.problems(counts, outcomes),
                         ["test_a: the output does not say how many tests ran",
                          "test_b: exit code -9"])

    def test_skips_are_read_from_the_verdict_line_only(self) -> None:
        outcome = Outcome("test_a", 1, "test_x (m.T.test_x) ... skipped 'skipped=9'\n"
                                       "Ran 4 tests in 0.1s\n\nFAILED (failures=1, skipped=2)\n")
        self.assertEqual(outcome.skipped, 2)

    def test_discovery_of_this_repository_finds_every_test_module(self) -> None:
        counts = run_tests.collect(ROOT / "tests")
        self.assertEqual(set(counts), {path.stem for path in (ROOT / "tests").glob("test*.py")})
        self.assertGreater(counts["test_run_tests"], 0)

    def test_a_discovery_that_cannot_run_fails_the_run(self) -> None:
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            code = run_tests.main(["--root", str(self.root), "--start", "missing"])
        self.assertEqual(code, 1)
        self.assertIn("run-tests: FAIL: discovery failed with exit code 1", output.getvalue())

    def test_workers_below_one_are_refused(self) -> None:
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as raised:
            run_tests.main(["--root", str(self.root), "--workers", "0"])
        self.assertEqual(raised.exception.code, 2)


if __name__ == "__main__":
    unittest.main()
