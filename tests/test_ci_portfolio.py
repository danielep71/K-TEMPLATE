"""Tests for the portfolio cost simulation (tools/ci_portfolio.py)."""

from __future__ import annotations

import contextlib
import io
import json
import re
import sys
import tempfile
import unittest
import unittest.mock
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))

import ci_portfolio  # noqa: E402
import ci_usage  # noqa: E402
from test_ci_usage import job, run  # noqa: E402

PRICES = ci_usage.load_prices(ci_usage.DEFAULT_PRICES)
SLIM, LINUX = ("ubuntu-slim",), ("ubuntu-24.04",)
B_LABELS, C_LABELS = ("self-hosted", "linux", "k-ci"), ("self-hosted", "windows", "excel")


def export(repository: str, *runs: dict[str, Any], private: bool = True,
           days: int = 30) -> dict[str, Any]:
    until = f"2026-12-{days:02d}"
    return {"schema_version": 1, "repository": repository, "private": private,
            "since": "2026-12-01", "until": until, "workflows": {}, "runs": list(runs),
            "artifacts": []}


def wf(name: str) -> str:
    return f".github/workflows/{name}"


def scenario(*moves: dict[str, Any], visibility: str = "private") -> dict[str, Any]:
    return {"name": "test", "visibility": visibility, "assumptions": ["Stated."],
            "moves": list(moves)}


class SimulationTests(unittest.TestCase):
    def test_no_move_keeps_every_job_where_it_ran(self) -> None:
        data = export("o/a", run(1, wf("ci.yml"), job(61, labels=LINUX), job(30, labels=SLIM)))
        result = ci_portfolio.simulate(scenario(), [data], PRICES)
        self.assertEqual(result["class_minutes"], {"A": 1, "B": 0, "C": 0, "D": 2, "unknown": 0})
        self.assertEqual(result["github_cost_before_included"], round(2 * 0.006 + 0.002, 2))

    def test_a_move_reprices_and_rebills_the_job(self) -> None:
        data = export("o/a", run(1, wf("ci.yml"), job(100, labels=LINUX, name="Build"),
                                 job(100, labels=LINUX, name="Lint")))
        moved = ci_portfolio.simulate(scenario(
            {"workflow": "ci.yml", "job": "lint", "to": "A", "duration_factor": 1.5}),
            [data], PRICES)
        # Build: 2 minutes on D. Lint: 150 s -> 3 minutes on A.
        self.assertEqual((moved["class_minutes"]["A"], moved["class_minutes"]["D"]), (3, 2))
        self.assertEqual(moved["list_cost"], round(2 * 0.006 + 3 * 0.002, 2))

    def test_the_duration_factor_applies_before_the_rounding(self) -> None:
        # 61 s x 1.5 = 91.5 s, billed 2 minutes; scaling the billed 2 minutes would give 3.
        data = export("o/a", run(1, wf("ci.yml"), job(61, labels=LINUX)))
        result = ci_portfolio.simulate(scenario(
            {"workflow": "ci.yml", "to": "D", "duration_factor": 1.5}), [data], PRICES)
        self.assertEqual(result["class_minutes"]["D"], 2)

    def test_a_move_to_b_is_free_and_counts_the_avoided_cost(self) -> None:
        data = export("o/a", run(1, wf("repository-integrity.yml"), job(600, labels=LINUX)))
        result = ci_portfolio.simulate(scenario(
            {"workflow": "repository-integrity.yml", "to": "B"}), [data], PRICES)
        self.assertEqual(result["class_minutes"]["B"], 10)
        self.assertEqual(result["github_cost_before_included"], 0.0)
        self.assertEqual(result["avoided_cost"], 0.06)

    def test_the_first_matching_move_wins_and_branch_and_event_narrow_it(self) -> None:
        data = export("o/a",
                      run(1, wf("repository-integrity.yml"), job(60, labels=LINUX)),
                      dict(run(2, wf("repository-integrity.yml"), job(60, labels=LINUX)),
                           head_branch="dependabot/pip/x"),
                      run(3, wf("repository-integrity.yml"), job(60, labels=LINUX),
                          event="push"))
        result = ci_portfolio.simulate(scenario(
            {"workflow": "repository-integrity.yml", "branch": "dependabot/*", "to": "D"},
            {"workflow": "repository-integrity.yml", "event": ["pull_request"], "to": "B"}),
            [data], PRICES)
        # The Dependabot run stays on D, the pull request moves, the push matches no move.
        self.assertEqual((result["class_minutes"]["B"], result["class_minutes"]["D"]), (1, 2))

    def test_run_share_scales_the_billed_minutes(self) -> None:
        data = export("o/a", *(run(n, wf("ci.yml"), job(61, labels=LINUX)) for n in range(4)))
        result = ci_portfolio.simulate(scenario(
            {"workflow": "ci.yml", "to": "D", "run_share": 0.5}), [data], PRICES)
        self.assertEqual(result["class_minutes"]["D"], 4)

    def test_minutes_are_scaled_to_thirty_days(self) -> None:
        data = export("o/a", run(1, wf("ci.yml"), job(60, labels=LINUX)), days=10)
        result = ci_portfolio.simulate(scenario(), [data], PRICES)
        self.assertEqual(result["class_minutes"]["D"], 3)
        self.assertEqual(result["repositories"][0]["days_read"], 10)

    def test_a_move_of_excel_work_to_a_hosted_class_is_refused(self) -> None:
        data = export("o/a", run(1, wf("excel.yml"), job(600, labels=C_LABELS, name="Excel")))
        for target in ("A", "D"):
            with self.subTest(target=target), self.assertRaisesRegex(ValueError, "Excel"):
                ci_portfolio.simulate(scenario({"workflow": "*", "to": target}), [data], PRICES)
        # Excel work may still move between self-hosted runners.
        result = ci_portfolio.simulate(scenario({"workflow": "*", "to": "C"}), [data], PRICES)
        self.assertEqual((result["class_minutes"]["C"], result["avoided_cost"]), (10, 0.0))

    def test_unknown_runners_are_counted_and_never_priced(self) -> None:
        data = export("o/a", run(1, wf("ci.yml"), job(600, labels=("ubuntu-24.04-16core",))))
        result = ci_portfolio.simulate(scenario(), [data], PRICES)
        self.assertEqual((result["class_minutes"]["unknown"], result["list_cost"]), (10, 0.0))

    def test_public_repositories_are_charged_only_when_the_scenario_makes_them_private(
            self) -> None:
        data = export("o/a", run(1, wf("ci.yml"), job(600, labels=LINUX)), private=False)
        actual = ci_portfolio.simulate(scenario(visibility="actual"), [data], PRICES)
        private = ci_portfolio.simulate(scenario(), [data], PRICES)
        self.assertEqual((actual["github_cost_before_included"], actual["list_cost"]),
                         (0.0, 0.06))
        self.assertEqual(private["github_cost_before_included"], 0.06)


class IncludedAmountTests(unittest.TestCase):
    def test_the_included_amount_is_applied_once_to_the_portfolio(self) -> None:
        # Two repositories of 2,500 Linux minutes each: 15 USD apiece, 30 USD together.
        datas = [export(name, run(1, wf("ci.yml"), job(2500 * 60, labels=LINUX)))
                 for name in ("o/a", "o/b")]
        result = ci_portfolio.simulate(scenario(), datas, PRICES)
        self.assertEqual([row["github_cost"] for row in result["repositories"]], [15.0, 15.0])
        self.assertEqual(result["included_amount"], 18.0)
        self.assertEqual(result["github_cost_before_included"], 30.0)
        # Applied per repository it would leave nothing to pay; once, it leaves 12.
        self.assertEqual(result["github_cost_after_included"], 12.0)

    def test_charges_below_the_included_amount_come_to_zero(self) -> None:
        data = export("o/a", run(1, wf("ci.yml"), job(600, labels=LINUX)))
        result = ci_portfolio.simulate(scenario(), [data], PRICES)
        self.assertEqual(result["github_cost_after_included"], 0.0)

    def test_the_default_price_table_states_the_included_amount(self) -> None:
        included = PRICES["included"]
        self.assertEqual(included["monthly"], 18.0)
        self.assertIn("docs.github.com", included["source"])


class ScenarioFileTests(unittest.TestCase):
    def write(self, folder: str, content: Any) -> Path:
        path = Path(folder) / "scenario.json"
        path.write_text(json.dumps(content), encoding="utf-8")
        return path

    def test_invalid_scenarios_are_refused(self) -> None:
        good = scenario({"workflow": "ci.yml", "to": "B"})
        bad = [
            dict(good, assumptions=[]),
            dict(good, assumptions="none"),
            dict(good, visibility="public"),
            dict(good, name=""),
            dict(good, extra=1),
            dict(good, moves=[{"workflow": "ci.yml", "to": "E"}]),
            dict(good, moves=[{"workflow": "ci.yml", "to": "B", "duration_factor": 0}]),
            dict(good, moves=[{"workflow": "ci.yml", "to": "B", "run_share": 1.5}]),
            dict(good, moves=[{"workflow": "ci.yml", "to": "B", "speed": 2}]),
            dict(good, moves=[{"to": "B"}]),
            dict(good, moves=[{"workflow": "ci.yml", "to": "B", "event": "push"}]),
            dict(good, moves=[{"workflow": "ci.yml", "to": "A", "sku": "windows"}]),
            dict(good, moves=[{"workflow": "ci.yml", "to": "D", "sku": "self_hosted"}]),
            dict(good, moves=[{"workflow": "ci.yml", "job": "(", "to": "B"}]),
        ]
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(ci_portfolio.load_scenario(self.write(tmp, good))["name"], "test")
            for content in bad:
                with self.subTest(content=content), self.assertRaises(Exception) as caught:
                    ci_portfolio.load_scenario(self.write(tmp, content))
                self.assertIsInstance(caught.exception, (ValueError, re.error))

    def test_the_five_default_scenarios_load_and_state_their_assumptions(self) -> None:
        paths = sorted(ci_portfolio.DEFAULT_SCENARIOS.glob("*.json"))
        self.assertEqual(len(paths), 5)
        scenarios = [ci_portfolio.load_scenario(path) for path in paths]
        self.assertEqual([item["visibility"] for item in scenarios],
                         ["actual", "private", "private", "private", "private"])
        for item in scenarios:
            with self.subTest(scenario=item["name"]):
                self.assertTrue(item["assumptions"])
                self.assertFalse(any(move["to"] in ci_portfolio.HOSTED
                                     and "excel" in move["workflow"] for move in item["moves"]))

    def test_the_default_scenarios_keep_fixed_placements_on_github_hosted_runners(
            self) -> None:
        for path in sorted(ci_portfolio.DEFAULT_SCENARIOS.glob("*.json")):
            moves = ci_portfolio.load_scenario(path)["moves"]
            for workflow, name in (("release.yml", "build"), ("codeql.yml", "Analyze (python)"),
                                   ("scorecard.yml", "Scorecard analysis")):
                record = {"workflow": workflow, "job": name, "branch": "main",
                          "event": "push"}
                with self.subTest(path=path.name, workflow=workflow):
                    move = ci_portfolio.matching_move({"moves": moves}, record)
                    self.assertTrue(move is None or move["to"] in ci_portfolio.HOSTED)
            dependabot = {"workflow": "repository-integrity.yml", "job": "Repository integrity",
                          "branch": "dependabot/pip/x", "event": "pull_request"}
            move = ci_portfolio.matching_move({"moves": moves}, dependabot)
            with self.subTest(path=path.name, branch="dependabot"):
                self.assertTrue(move is None or move["to"] == "D")


class CommandLineTests(unittest.TestCase):
    def run_main(self, *args: str) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = ci_portfolio.main(list(args))
        return code, out.getvalue(), err.getvalue()

    def test_a_portfolio_report_with_every_scenario_and_local_costs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "a.json"
            source.write_text(json.dumps(export("o/a", run(
                1, wf("repository-integrity.yml"), job(600, labels=LINUX),
                job(300, labels=C_LABELS)))), encoding="utf-8")
            local = Path(tmp) / "local.json"
            local.write_text(json.dumps({"currency": "EUR", "per_month": {
                "electricity": 4.5, "maintenance": 20}, "assumptions": ["Two hours."]}),
                encoding="utf-8")
            out = Path(tmp) / "out"
            code, text, err = self.run_main(str(source), "--local-costs", str(local),
                                            "--output-dir", str(out))
            self.assertEqual((code, err), (0, ""))
            self.assertEqual(text.count("## Scenario:"), 5)
            self.assertEqual(text.count("Assumptions ("), 5)
            self.assertIn("## Local costs", text)
            self.assertIn("Total: 24.50 EUR a month", text)
            self.assertIn("not added to any figure above", text)
            report = json.loads((out / "portfolio.json").read_text(encoding="utf-8"))
            self.assertEqual(report["covered"], ["o/a"])
            self.assertEqual(report["local_costs"]["total"], 24.5)
            # Local costs never reach the GitHub figures.
            for result in report["scenarios"]:
                self.assertLessEqual(result["github_cost_before_included"], 0.06)
            self.assertEqual((out / "portfolio.md").read_text(encoding="utf-8"), text)

    def test_unfinished_runs_mark_the_report_provisional(self) -> None:
        running = dict(job(None, runner=None), status="in_progress", conclusion=None)
        with tempfile.TemporaryDirectory() as tmp:
            only = Path(tmp) / "only.json"
            only.write_text(json.dumps(export("o/a", dict(run(1, wf("ci.yml"), running),
                                                          status="in_progress"))),
                            encoding="utf-8")
            done = Path(tmp) / "done.json"
            done.write_text(json.dumps(export("o/b", run(2, wf("ci.yml"), job(60)))),
                            encoding="utf-8")
            out = Path(tmp) / "out"
            code, text, _ = self.run_main(str(only), str(done), "--output-dir", str(out))
            self.assertEqual(code, 0)
            self.assertIn("**Provisional**", text)
            self.assertIn("`o/a` (1 runs, 1 unfinished jobs)", text)
            self.assertNotIn("`o/b` (", text)
            report = json.loads((out / "portfolio.json").read_text(encoding="utf-8"))
            self.assertEqual(report["provisional"], [
                {"repository": "o/a", "unfinished_runs": 1, "unfinished_jobs": 1}])
            code, text, _ = self.run_main(str(done), "--output-dir", str(out))
            self.assertNotIn("Provisional", text)
            report = json.loads((out / "portfolio.json").read_text(encoding="utf-8"))
            self.assertEqual(report["provisional"], [])

    def test_unreadable_repositories_are_listed_and_the_rest_reported(self) -> None:
        def collect(get: Any, repository: str, *args: Any) -> dict[str, Any]:
            if repository == "o/hidden":
                raise RuntimeError("GET repos/o/hidden: HTTP 404")
            return export(repository, run(1, wf("ci.yml"), job(60, labels=LINUX)))

        with tempfile.TemporaryDirectory() as tmp, \
                unittest.mock.patch.dict("os.environ", {"GITHUB_TOKEN": "x"}), \
                unittest.mock.patch.object(ci_usage, "collect", collect):
            code, text, _ = self.run_main("o/a", "o/hidden", "--since", "2026-12-01",
                                          "--until", "2026-12-30", "--output-dir", tmp,
                                          "--export-dir", str(Path(tmp) / "exports"))
            self.assertEqual(code, 0)
            self.assertTrue((Path(tmp) / "exports" / "o__a.json").is_file())
        self.assertIn("Repositories covered: `o/a`", text)
        self.assertIn("Not readable: `o/hidden` (GET repos/o/hidden: HTTP 404)", text)

    def test_errors_fail_with_a_message(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            excel = Path(tmp) / "a.json"
            excel.write_text(json.dumps(export("o/a", run(1, wf("excel.yml"),
                                                          job(60, labels=C_LABELS)))),
                             encoding="utf-8")
            refuse = Path(tmp) / "refuse.json"
            refuse.write_text(json.dumps(scenario({"workflow": "*", "to": "D"})),
                              encoding="utf-8")
            badlocal = Path(tmp) / "local.json"
            badlocal.write_text(json.dumps({"currency": "EUR", "per_month": {"power": -1}}),
                                encoding="utf-8")
            cases = [
                ([str(excel), "--scenario", str(refuse)], "no GitHub-hosted runner has Excel"),
                ([str(excel), "--local-costs", str(badlocal)], "invalid monthly amount"),
                (["not a source"], "neither an export file nor owner/name"),
            ]
            for args, message in cases:
                with self.subTest(args=args):
                    code, _, err = self.run_main(*args, "--output-dir", tmp)
                    self.assertEqual(code, 2)
                    self.assertIn(message, err)
            with unittest.mock.patch.dict("os.environ", {"GITHUB_TOKEN": ""}):
                code, _, err = self.run_main("o/a", "--output-dir", tmp)
            self.assertEqual(code, 2)
            self.assertIn("GITHUB_TOKEN", err)


if __name__ == "__main__":
    unittest.main()
