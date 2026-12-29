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
                self.assertIn("run-tests: PASS (6 of 6 collected test(s) ran, 0 class(es) or "
                              f"module(s) skipped as a whole, in 2 module(s) with {workers} "
                              "worker(s))", output)

    def test_a_class_or_module_skipped_as_a_whole_accounts_for_its_tests(self) -> None:
        # unittest leaves such tests out of its count: the run still passes.
        skipped_class = PASSING.replace(
            "class Passing(unittest.TestCase):\n",
            "class Passing(unittest.TestCase):\n    @classmethod\n    def setUpClass(cls):\n"
            "        raise unittest.SkipTest('optional file absent')\n\n")
        skipped_module = ("import unittest\n\n\ndef setUpModule():\n"
                          "    raise unittest.SkipTest('not here')\n\n\n" + PASSING)
        self.write({"test_a.py": PASSING, "test_b.py": skipped_class, "test_c.py": skipped_module})
        code, output = self.run_tests()
        self.assertEqual(code, 0, output)
        self.assertIn("run-tests: PASS (3 of 9 collected test(s) ran, 2 class(es) or module(s) "
                      "skipped as a whole", output)

    def test_a_setup_that_fails_instead_of_skipping_fails_the_run(self) -> None:
        broken = PASSING.replace(
            "class Passing(unittest.TestCase):\n",
            "class Passing(unittest.TestCase):\n    @classmethod\n    def setUpClass(cls):\n"
            "        raise RuntimeError('broken fixture')\n\n")
        self.write({"test_a.py": PASSING, "test_b.py": broken})
        code, output = self.run_tests()
        self.assertEqual(code, 1)
        self.assertIn("run-tests: FAIL: test_b: 3 collected test(s) did not run", output)
        self.assertIn("run-tests: FAIL: test_b: exit code 1", output)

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
        collected = ["test_a.A.test_1", "test_a.A.test_2", "test_b.B.test_1", "test_b.B.test_2"]
        outcomes = [Outcome("test_a", 0, "", ("test_a.A.test_1", "test_a.A.test_2")),
                    Outcome("test_b", 0, "", ("test_b.B.test_1",))]
        self.assertEqual(run_tests.problems(collected, outcomes),
                         ["test_b: 1 collected test(s) did not run, such as test_b.B.test_2"])

    def test_a_skip_of_one_class_accounts_only_for_that_class(self) -> None:
        collected = ["test_a.A.test_1", "test_a.AB.test_1", "test_a.B.test_1"]
        outcomes = [Outcome("test_a", 0, "", ("test_a.B.test_1",),
                            ("setUpClass (test_a.A)",))]
        self.assertEqual(run_tests.problems(collected, outcomes),
                         ["test_a: 1 collected test(s) did not run, such as test_a.AB.test_1"])

    def test_a_test_that_discovery_did_not_collect_fails(self) -> None:
        outcomes = [Outcome("test_a", 0, "", ("test_a.A.test_1", "test_a.A.test_9"))]
        self.assertEqual(run_tests.problems(["test_a.A.test_1"], outcomes),
                         ["test_a: 1 test(s) ran that discovery did not collect, such as "
                          "test_a.A.test_9"])

    def test_a_module_without_a_record_or_whose_process_fails_fails(self) -> None:
        outcomes = [Outcome("test_a", 0, "killed\n"),
                    Outcome("test_b", -9, "", ("test_b.B.test_1",))]
        self.assertEqual(run_tests.problems(["test_a.A.test_1", "test_b.B.test_1"], outcomes),
                         ["test_a: the process left no record of the tests it ran",
                          "test_b: exit code -9"])

    def test_discovery_of_this_repository_finds_every_test_module(self) -> None:
        collected = run_tests.collect(ROOT / "tests", ROOT)
        self.assertEqual({run_tests.module_of(test_id) for test_id in collected},
                         {path.stem for path in (ROOT / "tests").glob("test*.py")})
        self.assertIn("test_run_tests.RunTestsTest.test_a_failing_test_fails_the_run", collected)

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
