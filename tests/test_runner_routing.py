"""Tests for the runner routing of the workflows: the reviewed allowlist, the
runs-on expression each listed job carries, simulated against each profile
and event, and the summary step (docs/repo_governance/RUNNERS.md, "Setting the
profile")."""

from __future__ import annotations

import contextlib
import copy
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
sys.path.insert(0, str(ROOT / "tests"))

import runner_routing  # noqa: E402
from test_runner_security import GITHUB_HOSTED, gated_route  # noqa: E402
from test_workflow_controls import workflows  # noqa: E402

ALLOWLIST = runner_routing.load()
VARIABLE = ALLOWLIST.variable
EVENTS = ("push", "workflow_dispatch", "pull_request")


def context(profile: str | None, event: str = "push", **flags: bool) -> dict[str, Any]:
    return runner_routing.event_context(VARIABLE, profile, event, **flags)


DOCUMENTS: dict[str, Any] = workflows()  # type: ignore[no-untyped-call]


def documents() -> dict[str, Any]:
    """A copy of the parsed workflows, read once."""
    return copy.deepcopy(DOCUMENTS)


VALID: dict[str, Any] = json.loads(runner_routing.ALLOWLIST.read_text(encoding="utf-8"))


class AllowlistTests(unittest.TestCase):
    def test_the_allowlist_of_this_repository_is_valid_and_matches_the_workflows(self) -> None:
        self.assertEqual(runner_routing.workflow_problems(ALLOWLIST, documents()), [])
        self.assertEqual(ALLOWLIST.variable, "CI_RUNNER_PROFILE")
        for name in runner_routing.HOSTED_CLASSES:
            self.assertIn(ALLOWLIST.classes[name], GITHUB_HOSTED)

    def invalid(self, change: Any) -> str:
        data = copy.deepcopy(VALID)
        change(data)
        with self.assertRaises(runner_routing.AllowlistError) as caught:
            runner_routing.parse(json.dumps(data))
        return str(caught.exception)

    def test_a_broken_allowlist_fails_and_never_falls_back(self) -> None:
        def entry(**values: Any) -> Any:
            return lambda data: data["jobs"][0].update(values)

        cases: dict[str, Any] = {
            "missing variable": lambda data: data.pop("variable"),
            "extra key": lambda data: data.update(extra=1),
            "lower-case variable": lambda data: data.update(variable="ci_profile"),
            "unknown class": lambda data: data["classes"].update(E="ubuntu-24.04"),
            "class missing": lambda data: data["classes"].pop("C"),
            "hosted class with a list": lambda data: data["classes"].update(D=["ubuntu-24.04"]),
            "self-hosted class not starting with self-hosted":
                lambda data: data["classes"].update(B=["linux", "self-hosted"]),
            "self-hosted class with a free-text label":
                lambda data: data["classes"].update(B=["self-hosted", "${{ github.ref }}"]),
            "repeated label": lambda data: data["classes"].update(B=["self-hosted", "self-hosted"]),
            "jobs not a list": lambda data: data.update(jobs={}),
            "unknown job key": entry(extra=True),
            "hosted class unknown": entry(**{"class": "E"}),
            "self-hosted job class": entry(**{"class": "B"}),
            "moves to Excel": entry(moves_to="C"),
            "moves to a hosted class": entry(moves_to="D"),
            "profile GITHUB_HOSTED": entry(profiles=["GITHUB_HOSTED"]),
            "unknown profile": entry(profiles=["FAST"]),
            "no profile": entry(profiles=[]),
            "repeated profile": entry(profiles=["HYBRID", "HYBRID"]),
            "workflow path": entry(workflow="../ci.yml"),
            "job id with an expression": entry(job="${{ x }}"),
            "job listed twice": lambda data: data["jobs"].append(dict(data["jobs"][0])),
        }
        for name, change in cases.items():
            with self.subTest(case=name):
                self.assertTrue(self.invalid(change))
        self.assertIn("Excel work", self.invalid(entry(moves_to="C")))
        for text in ("", "{", "[]", "null"):
            with self.subTest(text=text), self.assertRaises(runner_routing.AllowlistError):
                runner_routing.parse(text)
        with self.assertRaises(runner_routing.AllowlistError):
            runner_routing.load(ROOT / "missing-runner-classes.json")

    def test_profiles_are_kept_in_their_documented_order(self) -> None:
        data = copy.deepcopy(VALID)
        data["jobs"][0]["profiles"] = ["SELF_HOSTED_PREFERRED", "HYBRID"]
        self.assertEqual(runner_routing.parse(json.dumps(data)).routes[0].profiles,
                         ("HYBRID", "SELF_HOSTED_PREFERRED"))


class WorkflowTests(unittest.TestCase):
    def test_a_workflow_that_differs_from_the_allowlist_fails(self) -> None:
        route = ALLOWLIST.routes[0]

        def problems(change: Any) -> list[str]:
            found = documents()
            change(found[route.workflow]["jobs"])
            return runner_routing.workflow_problems(ALLOWLIST, found)

        def first_step(jobs: Any) -> Any:
            return jobs[route.job]["steps"][0]

        cases: dict[str, Any] = {
            "literal self-hosted runs-on": lambda jobs: jobs[route.job].update(
                {"runs-on": "self-hosted"}),
            "other profiles": lambda jobs: jobs[route.job].update(
                {"runs-on": jobs[route.job]["runs-on"].replace("HYBRID", "OTHER")}),
            "summary step missing": lambda jobs: jobs[route.job]["steps"].pop(0),
            "summary step changed": lambda jobs: first_step(jobs).update(run="echo"),
            "summary class changed": lambda jobs: first_step(jobs)["env"].update(
                HOSTED_CLASS="A"),
            "summary step with a condition": lambda jobs: first_step(jobs).update(
                {"if": "false"}),
            "job removed": lambda jobs: jobs.pop(route.job),
            "unlisted job reads the profile": lambda jobs: jobs.update(other={
                "runs-on": f"${{{{ vars.{VARIABLE} == 'X' && 'a' || 'ubuntu-24.04' }}}}"}),
        }
        for name, change in cases.items():
            with self.subTest(case=name):
                self.assertTrue(problems(change), name)

    def test_a_deleted_workflow_skips_its_entries(self) -> None:
        found = documents()
        found.pop(ALLOWLIST.routes[0].workflow)
        self.assertEqual(runner_routing.workflow_problems(ALLOWLIST, found), [])

    def test_no_workflow_reads_the_allowlist_when_it_runs(self) -> None:
        # Routing reads only the repository variable and the event, so a pull
        # request that edits the allowlist cannot change the routing of its run.
        for path in (ROOT / ".github/workflows").glob("*.y*ml"):
            with self.subTest(workflow=path.name):
                self.assertNotIn("runner-classes.json", path.read_text(encoding="utf-8"))

    def test_every_listed_runs_on_is_a_gated_route_of_the_security_rules(self) -> None:
        for route in ALLOWLIST.routes:
            with self.subTest(job=route.job):
                runs_on = runner_routing.expression(ALLOWLIST, route)
                self.assertTrue(gated_route(runs_on))  # type: ignore[no-untyped-call]


class SimulationTests(unittest.TestCase):
    def runner(self, workflow: str, job: str, value: dict[str, Any]) -> Any:
        runs_on = DOCUMENTS[workflow]["jobs"][job]["runs-on"]
        if not isinstance(runs_on, str) or "${{" not in runs_on:
            return runs_on
        return runner_routing.evaluate(runs_on, value)

    def test_with_the_variable_unset_every_job_runs_where_it_runs_today(self) -> None:
        for workflow, document in DOCUMENTS.items():
            for job_id, job in document["jobs"].items():
                if "uses" in job:
                    continue
                route = ALLOWLIST.route(workflow, job_id)
                for event in EVENTS:
                    for profile in (None, "", "GITHUB_HOSTED", "github_hosted", "FAST"):
                        with self.subTest(job=(workflow, job_id), event=event, profile=profile):
                            found = self.runner(workflow, job_id, context(profile, event))
                            expected = (ALLOWLIST.classes[route.hosted] if route
                                        else job["runs-on"])
                            self.assertEqual(found, expected)
                            self.assertIn(str(found).lower(), GITHUB_HOSTED)

    def test_each_profile_moves_exactly_the_jobs_the_allowlist_names(self) -> None:
        for route in ALLOWLIST.routes:
            labels = list(ALLOWLIST.classes[route.moves_to])
            hosted = ALLOWLIST.classes[route.hosted]
            for profile in runner_routing.MOVING_PROFILES:
                expected = labels if profile in route.profiles else hosted
                for event in EVENTS:
                    with self.subTest(job=route.job, profile=profile, event=event):
                        self.assertEqual(self.runner(route.workflow, route.job,
                                                     context(profile, event)), expected)
                        self.assertEqual(self.runner(route.workflow, route.job,
                                                     context(profile.lower(), event)), expected)

    def test_untrusted_pull_requests_stay_github_hosted_in_every_profile(self) -> None:
        for route in ALLOWLIST.routes:
            hosted = ALLOWLIST.classes[route.hosted]
            for profile in runner_routing.PROFILES:
                for flags in ({"fork": True}, {"bot": True}, {"private": False},
                              {"fork": True, "bot": True}):
                    with self.subTest(job=route.job, profile=profile, flags=flags):
                        found = self.runner(route.workflow, route.job,
                                            context(profile, "pull_request", **flags))
                        self.assertEqual(found, hosted)

    def test_a_repository_that_turns_private_moves_its_pull_requests_on_its_own(self) -> None:
        route = ALLOWLIST.routes[0]
        profile = route.profiles[0]
        public = self.runner(route.workflow, route.job,
                             context(profile, "pull_request", private=False))
        private = self.runner(route.workflow, route.job,
                              context(profile, "pull_request", private=True))
        self.assertEqual(public, ALLOWLIST.classes[route.hosted])
        self.assertEqual(private, list(ALLOWLIST.classes[route.moves_to]))

    def test_the_evaluator_follows_github_expression_rules(self) -> None:
        evaluate = runner_routing.evaluate
        self.assertEqual(evaluate("'a' && 'b' || 'c'", {}), "b")
        self.assertEqual(evaluate("'' && 'b' || 'c'", {}), "c")
        self.assertTrue(evaluate("'Bot' == 'bot'", {}))
        self.assertTrue(evaluate("missing.value != 'x'", {}))
        self.assertIsNone(evaluate("a.b.c", {"a": {"b": None}}))
        self.assertTrue(evaluate("!(1 == 2)", {}))
        self.assertTrue(evaluate("contains(fromJSON('[\"A\",\"B\"]'), 'b')", {}))
        self.assertFalse(evaluate("contains(fromJSON('[\"A\"]'), '')", {}))
        self.assertEqual(evaluate("${{ 'it''s' }}", {}), "it's")
        for text in ("a &&", "f(x)", "'open", "(a"):
            with self.subTest(text=text), self.assertRaises(ValueError):
                evaluate(text, {"a": 1, "x": 1})


@unittest.skipUnless(shutil.which("bash"), "bash is not installed")
class SummaryStepTests(unittest.TestCase):
    def summary(self, profile: str | None, environment: str, moves_in: str) -> str:
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "summary.md"
            values = {"PATH": os.environ.get("PATH", ""), "GITHUB_STEP_SUMMARY": str(target),
                      "GITHUB_JOB": "check", "RUNNER_ENVIRONMENT": environment,
                      "MOVES_IN": moves_in, "HOSTED_CLASS": "D", "SELF_HOSTED_CLASS": "B"}
            if profile is not None:
                values["PROFILE"] = profile
            subprocess.run(["bash", "-e", "-c", runner_routing.SUMMARY_SCRIPT], env=values,
                           check=True, capture_output=True)
            return target.read_text(encoding="utf-8")

    def test_every_path_writes_one_line_with_the_class_and_the_reason(self) -> None:
        cases = {
            (None, "github-hosted", "HYBRID"): "class D, GitHub-hosted: profile GITHUB_HOSTED "
                                               "does not move this job",
            ("HYBRID", "self-hosted", "HYBRID"): "class B, self-hosted: profile HYBRID moves",
            ("hybrid", "github-hosted", "HYBRID"): "profile HYBRID moves this job, but the "
                                                   "trust rule refuses this event",
            ("HYBRID", "github-hosted", "SELF_HOSTED_PREFERRED"): "profile HYBRID does not move",
            ("FAST", "github-hosted", "HYBRID"): "profile FAST is not recognised, so the job "
                                                 "stays GitHub-hosted",
            ("HYBRID SELF", "github-hosted", "HYBRID SELF_HOSTED_PREFERRED"): "not recognised",
        }
        for (profile, environment, moves_in), text in cases.items():
            with self.subTest(profile=profile, environment=environment):
                summary = self.summary(profile, environment, moves_in)
                self.assertEqual(summary.count("Runner for check: "), 1, summary)
                self.assertIn(text, summary)


class CommandLineTests(unittest.TestCase):
    def test_the_check_passes_here_and_fails_on_an_invalid_allowlist(self) -> None:
        with contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(runner_routing.main([]), 0)
        self.assertIn("PASS", out.getvalue())
        with tempfile.TemporaryDirectory() as tmp:
            broken = Path(tmp) / "runner-classes.json"
            broken.write_text("{", encoding="utf-8")
            with contextlib.redirect_stderr(io.StringIO()) as err:
                self.assertEqual(runner_routing.main(["--allowlist", str(broken)]), 1)
        self.assertIn("not valid JSON", err.getvalue())

    def test_show_prints_the_runs_on_and_the_step_of_every_listed_job(self) -> None:
        with contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(runner_routing.main(["--show"]), 0)
        for route in ALLOWLIST.routes:
            self.assertIn(runner_routing.expression(ALLOWLIST, route), out.getvalue())
        self.assertIn(runner_routing.SUMMARY_STEP_NAME, out.getvalue())


if __name__ == "__main__":
    unittest.main()
