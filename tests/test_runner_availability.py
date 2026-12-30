"""Tests for runner availability: the decision before a job starts, and the
rule that a required check never waits for a self-hosted runner
(docs/repo_governance/RUNNERS.md, "Availability and recovery")."""

from __future__ import annotations

import contextlib
import io
import json
import os
import re
import sys
import tempfile
import unittest
import unittest.mock
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
sys.path.insert(0, str(ROOT / "tests"))

import runner_decision  # noqa: E402
import runner_routing  # noqa: E402
from test_runner_security import GITHUB_HOSTED  # noqa: E402
from test_workflow_controls import load_text, workflows  # noqa: E402

GUIDE = ROOT / "docs/repo_governance/RUNNERS.md"
SETTINGS = ROOT / "docs/setup/repository-settings.json"
ALWAYS = re.compile(r"^(?:\$\{\{\s*)?(?:always\(\)|!\s*cancelled\(\))(?:\s*\}\})?$")
RESULTS_EXPRESSION = "${{ join(needs.*.result, ' ') }}"
RESULTS_COMMAND = 'for result in $RESULTS; do test "$result" = success; done'


def required_contexts(settings: Any) -> set[str]:
    """Every status check context a ruleset of the settings file requires."""
    found: set[str] = set()

    def walk(value: Any) -> None:
        if isinstance(value, dict):
            for check in value.get("required_status_checks") or []:
                if isinstance(check, dict) and "context" in check:
                    found.add(str(check["context"]))
            for item in value.values():
                walk(item)
        elif isinstance(value, list):
            for item in value:
                walk(item)

    walk(settings)
    return found


def compact(text: Any) -> str:
    return " ".join(str(text).split())


def enforces_results(job: Any) -> bool:
    """True when a job has the result step of the guide: it reads every
    needed job's result and fails unless each is success."""
    for step in job.get("steps") or []:
        env = step.get("env") or {}
        if (compact(env.get("RESULTS")) == RESULTS_EXPRESSION
                and compact(step.get("run")) == RESULTS_COMMAND
                and "if" not in step and not step.get("continue-on-error")
                and step.get("shell") in (None, "bash")):
            return True
    return False


def required_check_problems(documents: dict[str, Any], contexts: set[str],
                            allowlist: runner_routing.Allowlist | None = None) -> list[str]:
    """Every required check that could wait for a self-hosted runner, change
    its name, or pass without running.

    A required job runs on one GitHub-hosted image label, or on the route the
    runner allowlist gives it when that route moves it in no profile but
    SELF_HOSTED_PREFERRED; it falls back to its hosted label otherwise, and
    still runs. Its name holds no expression, so it is the same in every
    profile, and no condition but always() or !cancelled() can skip it. A
    skipped job
    reports success and satisfies a required check, and GitHub skips a job
    when a job it needs fails. So a required job that needs other jobs is the
    result job of the guide: it runs always, tolerates no failure, and its
    result step fails unless every needed job succeeded."""
    allowlist = runner_routing.load() if allowlist is None else allowlist
    problems = []
    matched: set[str] = set()
    for workflow, document in sorted(documents.items()):
        jobs = (document or {}).get("jobs") or {}
        for job_id, job in jobs.items():
            name = str(job.get("name") or job_id)
            computed = [context for context in contexts if "${{" in name and context in name]
            if name not in contexts and job_id not in contexts and not computed:
                continue
            matched.add(name if name in contexts else job_id if job_id in contexts
                        else computed[0])
            where = f"{workflow}: required check {name!r}"
            runs_on = job.get("runs-on")
            route = allowlist.route(workflow, job_id)
            routed = (route is not None and compact(runs_on)
                      == runner_routing.expression(allowlist, route))
            if routed and route and set(route.profiles) - {"SELF_HOSTED_PREFERRED"}:
                problems.append(f"{where} moves to a self-hosted runner in "
                                f"{', '.join(route.profiles)}, not only in SELF_HOSTED_PREFERRED")
            elif not routed and not (isinstance(runs_on, str)
                                     and runs_on.lower() in GITHUB_HOSTED):
                problems.append(f"{where} runs on {runs_on!r}, which can wait for a "
                                "self-hosted runner")
            if "${{" in str(job.get("name") or ""):
                problems.append(f"{where} computes its name, which can change with the profile")
            if "if" in job and not ALWAYS.match(compact(job["if"])):
                problems.append(f"{where} has a condition that can skip it, and a skipped "
                                "check passes")
            needs = job.get("needs") or []
            needs = [needs] if isinstance(needs, str) else needs
            if job.get("continue-on-error"):
                problems.append(f"{where} continues on error, so it never fails")
            if not needs:
                continue
            if "if" not in job:
                problems.append(f"{where} needs {needs} but its condition is not always() "
                                "or !cancelled(): a failed job it needs skips it, and a "
                                "skipped check passes")
            if not enforces_results(job):
                problems.append(f"{where} has no result step that fails unless every job "
                                "it needs succeeded")
    problems += [f"required check {context!r} has no job" for context in sorted(contexts - matched)]
    return problems


ALL_STATES = ("online", "offline", "busy", "unknown")


class DecisionTests(unittest.TestCase):
    def decide(self, **overrides: Any) -> runner_decision.Decision:
        values: dict[str, Any] = {"profile": "HYBRID", "workload": "B", "eligible": True,
                                  "trusted": True, "required": False, "state": "unknown",
                                  "fallback": False}
        values.update(overrides)
        return runner_decision.decide(**values)

    def test_the_default_profile_never_uses_a_self_hosted_runner(self) -> None:
        for profile in ("", "  ", "GITHUB_HOSTED"):
            for state in ALL_STATES:
                with self.subTest(profile=profile, state=state):
                    self.assertEqual(self.decide(profile=profile, state=state).runner_class, "D")
                    self.assertIsNone(self.decide(profile=profile, state=state,
                                                  eligible=False).runner_class)
                    self.assertIsNone(self.decide(profile=profile, state=state,
                                                  workload="C").runner_class)

    def test_an_online_runner_takes_the_work(self) -> None:
        for profile in ("HYBRID", "SELF_HOSTED_PREFERRED"):
            for workload in ("B", "C"):
                with self.subTest(profile=profile, workload=workload):
                    decision = self.decide(profile=profile, workload=workload, state="online",
                                           fallback=True)
                    self.assertEqual(decision.runner_class, workload)
                    self.assertIn("runner online", decision.reason)

    def test_without_fallback_the_work_waits_for_its_runner(self) -> None:
        for state in ("offline", "busy", "unknown"):
            with self.subTest(state=state):
                decision = self.decide(state=state)
                self.assertEqual(decision.runner_class, "B")
                self.assertIn("fallback disabled", decision.reason)

    def test_fallback_moves_eligible_work_whenever_the_runner_is_not_known_online(
            self) -> None:
        for state in ("offline", "busy", "unknown"):
            with self.subTest(state=state):
                decision = self.decide(state=state, fallback=True)
                self.assertEqual(decision.runner_class, "D")
                self.assertIn(f"runner {state}; fallback", decision.reason)

    def test_work_not_eligible_never_falls_back(self) -> None:
        for state in ("offline", "busy", "unknown"):
            with self.subTest(state=state):
                decision = self.decide(state=state, fallback=True, eligible=False)
                self.assertEqual(decision.runner_class, "B")
                self.assertIn("not eligible", decision.reason)

    def test_excel_work_never_moves_to_a_github_hosted_runner(self) -> None:
        for state in ALL_STATES:
            for profile in runner_decision.PROFILES:
                with self.subTest(state=state, profile=profile):
                    decision = self.decide(workload="C", eligible=True, fallback=True,
                                           state=state, profile=profile)
                    self.assertIn(decision.runner_class, ("C", None))
        self.assertIn("Excel work never moves",
                      self.decide(workload="C", fallback=True, state="offline").reason)

    def test_an_untrusted_event_never_reaches_a_self_hosted_runner(self) -> None:
        for state in ALL_STATES:
            with self.subTest(state=state):
                self.assertEqual(self.decide(trusted=False, state=state).runner_class, "D")
                self.assertIsNone(self.decide(trusted=False, state=state,
                                              workload="C").runner_class)

    def test_a_required_check_never_waits_for_a_self_hosted_runner_in_hybrid(self) -> None:
        for state in ALL_STATES:
            with self.subTest(state=state):
                self.assertEqual(self.decide(required=True, state=state).runner_class, "D")
                self.assertIsNone(self.decide(required=True, state=state,
                                              eligible=False).runner_class)
        # SELF_HOSTED_PREFERRED accepts the wait, and the guide's manual recovery.
        self.assertEqual(self.decide(required=True, profile="SELF_HOSTED_PREFERRED",
                                     state="online").runner_class, "B")

    def test_an_unreadable_decision_falls_back_only_for_eligible_work(self) -> None:
        for overrides in ({"profile": "hybrid"}, {"profile": "SELF-HOSTED"},
                          {"state": "asleep"}):
            with self.subTest(overrides=overrides):
                decision = self.decide(**overrides)
                self.assertEqual(decision.runner_class, "D")
                self.assertIn("decision unreadable", decision.reason)
                self.assertIsNone(self.decide(**overrides, eligible=False).runner_class)
        self.assertIsNone(self.decide(workload="D").runner_class)


class CommandLineTests(unittest.TestCase):
    def run_main(self, *args: str) -> tuple[int, str, str, str]:
        with tempfile.TemporaryDirectory() as tmp:
            summary, output = Path(tmp) / "summary.md", Path(tmp) / "output.txt"
            out = io.StringIO()
            environment = {"GITHUB_STEP_SUMMARY": str(summary), "GITHUB_OUTPUT": str(output)}
            with unittest.mock.patch.dict(os.environ, environment), \
                    contextlib.redirect_stdout(out):
                code = runner_decision.main(["--job", "Build", *args])
            return (code, out.getvalue(),
                    summary.read_text(encoding="utf-8") if summary.exists() else "",
                    output.read_text(encoding="utf-8") if output.exists() else "")

    BASE = ("--workload", "B", "--eligible", "true", "--trusted", "true", "--required", "false")

    def test_every_path_writes_one_summary_line_with_class_and_reason(self) -> None:
        cases = {
            "self-hosted": (("--profile", "HYBRID", "--runner-state", "online"),
                            0, 'class B (["self-hosted", "linux", "x64", "k-ci"])'),
            "fallback": (("--profile", "HYBRID", "--fallback", "true"),
                         0, 'class D ("ubuntu-24.04")'),
            "waits": (("--profile", "HYBRID",), 0, "waits for it (fallback disabled)"),
            "default": ((), 0, "profile GITHUB_HOSTED uses no self-hosted runner"),
            "unreadable": (("--profile", "nonsense"), 0, "decision unreadable"),
            "not run": (("--profile", "GITHUB_HOSTED", "--eligible", "false"), 1, "not run."),
        }
        for name, (extra, expected_code, text) in cases.items():
            with self.subTest(name=name):
                code, out, summary, output = self.run_main(*self.BASE, *extra)
                self.assertEqual(code, expected_code)
                self.assertEqual(summary.count("Runner decision for Build:"), 1)
                self.assertIn("Reason:", summary)
                self.assertIn(text, summary)
                self.assertEqual(out.strip(), summary.strip())
                if expected_code:
                    # A job that cannot run gets no runner, so its work job cannot start.
                    self.assertEqual(output, "")
                else:
                    self.assertRegex(output, r"(?m)^runner=.+$")
                    self.assertRegex(output, r"(?m)^class=[BCD]$")

    def test_the_runner_output_is_json_for_runs_on(self) -> None:
        _, _, _, output = self.run_main(*self.BASE, "--profile", "HYBRID", "--runner-state",
                                        "online")
        runner = dict(line.split("=", 1) for line in output.splitlines())["runner"]
        self.assertEqual(json.loads(runner), ["self-hosted", "linux", "x64", "k-ci"])

    def test_arguments_are_validated(self) -> None:
        for args in (["--workload", "B"], [*self.BASE[:-1], "yes"]):
            with self.subTest(args=args), contextlib.redirect_stderr(io.StringIO()), \
                    self.assertRaises(SystemExit):
                runner_decision.main(["--job", "Build", *args])


REQUIRED_FIXTURE = """
on: pull_request
permissions: {}
jobs:
  decide:
    runs-on: ubuntu-slim
    outputs:
      runner: ${{ steps.decision.outputs.runner }}
    steps:
      - id: decision
        run: python tools/runner_decision.py --job "Integrity checks" --workload B --eligible true --trusted true --required true
  checks:
    name: Integrity checks
    needs: decide
    runs-on: ${{ fromJSON(needs.decide.outputs.runner) }}
    steps:
      - run: echo
  result:
    name: Repository integrity
    needs: [decide, checks]
    if: always()
    runs-on: ubuntu-slim
    steps:
      - env:
          RESULTS: ${{ join(needs.*.result, ' ') }}
        run: for result in $RESULTS; do test "$result" = success; done
"""


class RequiredCheckTests(unittest.TestCase):
    def problems(self, text: str) -> list[str]:
        document = load_text(text)  # type: ignore[no-untyped-call]
        return required_check_problems({"ci.yml": document}, {"Repository integrity"})

    def test_no_required_check_of_this_repository_can_wait_or_pass_unrun(self) -> None:
        contexts = required_contexts(json.loads(SETTINGS.read_text(encoding="utf-8")))
        self.assertIn("Repository integrity", contexts)
        documents = workflows()  # type: ignore[no-untyped-call]
        self.assertEqual(required_check_problems(documents, contexts), [])

    def test_a_hosted_required_check_or_a_result_job_passes(self) -> None:
        self.assertEqual(self.problems(REQUIRED_FIXTURE), [])
        self.assertEqual(self.problems(REQUIRED_FIXTURE.replace("if: always()", "if: ${{ !cancelled() }}")),
                         [])
        self.assertEqual(self.problems(REQUIRED_FIXTURE.replace("if: always()",
                                                                "if: ${{ always() }}")), [])
        plain = "on: pull_request\njobs:\n  check:\n    name: Repository integrity\n" \
                "    runs-on: ubuntu-24.04\n    steps:\n      - run: echo\n"
        self.assertEqual(self.problems(plain), [])

    def test_a_required_check_that_could_wait_or_pass_unrun_fails(self) -> None:
        routed = REQUIRED_FIXTURE.replace("name: Integrity checks", "name: Repository integrity",
                                          1).replace("name: Repository integrity\n    needs: "
                                                     "[decide, checks]", "name: Result\n    "
                                                     "needs: [decide, checks]")
        cases = {
            "routed through the decision": routed,
            "self-hosted label": REQUIRED_FIXTURE.replace(
                "if: always()\n    runs-on: ubuntu-slim",
                "if: always()\n    runs-on: [self-hosted, linux]"),
            "custom label": REQUIRED_FIXTURE.replace(
                "if: always()\n    runs-on: ubuntu-slim", "if: always()\n    runs-on: ubuntu-excel"),
            "variable": REQUIRED_FIXTURE.replace(
                "if: always()\n    runs-on: ubuntu-slim",
                "if: always()\n    runs-on: ${{ vars.RUNNER }}"),
            "no always": REQUIRED_FIXTURE.replace("    if: always()\n", ""),
            "success only": REQUIRED_FIXTURE.replace("if: always()", "if: success()"),
            "always gated on success": REQUIRED_FIXTURE.replace(
                "if: always()", "if: ${{ always() && needs.checks.result == 'success' }}"),
            "logging only": REQUIRED_FIXTURE.replace(
                'run: for result in $RESULTS; do test "$result" = success; done',
                'run: echo "$RESULTS"'),
            "one result only": REQUIRED_FIXTURE.replace(
                "join(needs.*.result, ' ')", "needs.checks.result"),
            "result step skipped": REQUIRED_FIXTURE.replace(
                "      - env:\n", "      - if: false\n        env:\n"),
            "result step tolerates failure": REQUIRED_FIXTURE.replace(
                "      - env:\n", "      - continue-on-error: true\n        env:\n"),
            "result step in another shell": REQUIRED_FIXTURE.replace(
                "      - env:\n", "      - shell: pwsh\n        env:\n"),
            "job tolerates failure": REQUIRED_FIXTURE.replace(
                "    if: always()\n", "    if: always()\n    continue-on-error: true\n"),
        }
        for name, text in cases.items():
            with self.subTest(name=name):
                self.assertTrue(self.problems(text), name)

    @staticmethod
    def allowlist(*profiles: str) -> runner_routing.Allowlist:
        return runner_routing.parse(json.dumps({
            "variable": "CI_RUNNER_PROFILE",
            "classes": {"A": "ubuntu-slim", "B": ["self-hosted", "linux"],
                        "C": ["self-hosted", "windows"], "D": "ubuntu-24.04"},
            "jobs": [{"workflow": "ci.yml", "job": "check", "class": "D", "moves_to": "B",
                      "profiles": list(profiles)}]}))

    def routed(self, allowlist: runner_routing.Allowlist, **job: Any) -> list[str]:
        route = allowlist.routes[0]
        document = {"jobs": {"check": {"name": "Repository integrity",
                                       "runs-on": runner_routing.expression(allowlist, route),
                                       "steps": [{"run": "echo"}], **job}}}
        return required_check_problems({"ci.yml": document}, {"Repository integrity"},
                                       allowlist)

    def test_a_required_check_routed_only_in_self_hosted_preferred_passes(self) -> None:
        self.assertEqual(self.routed(self.allowlist("SELF_HOSTED_PREFERRED")), [])

    def test_a_routed_required_check_that_can_wait_skip_or_rename_fails(self) -> None:
        preferred = self.allowlist("SELF_HOSTED_PREFERRED")
        cases = {
            "moves in HYBRID": self.routed(self.allowlist("HYBRID", "SELF_HOSTED_PREFERRED")),
            "condition": self.routed(preferred, **{"if": "github.event_name == 'push'"}),
            "computed name": self.routed(preferred, name=(
                "${{ vars.CI_RUNNER_PROFILE == 'X' && 'Other' || 'Repository integrity' }}")),
            "not in the allowlist": required_check_problems(
                {"other.yml": {"jobs": {"check": {
                    "name": "Repository integrity",
                    "runs-on": runner_routing.expression(preferred, preferred.routes[0])}}}},
                {"Repository integrity"}, preferred),
        }
        for name, problems in cases.items():
            with self.subTest(case=name):
                self.assertTrue(problems, name)
        self.assertEqual(len(cases["computed name"]), 1)
        self.assertIn("computes its name", cases["computed name"][0])

    def test_a_required_check_with_no_job_fails(self) -> None:
        self.assertEqual(required_check_problems({}, {"Repository integrity"}),
                         ["required check 'Repository integrity' has no job"])


class GuideTests(unittest.TestCase):
    def test_the_guide_records_the_policy_and_the_verified_token_result(self) -> None:
        text = GUIDE.read_text(encoding="utf-8")
        section = text.split("## 🩺 Availability and recovery", 1)[1].split("\n## ", 1)[0]
        for case in ("Online and free", "Busy", "Offline briefly", "Offline for long",
                     "Configuration missing", "Operating system incompatible",
                     "Software missing", "Failure during the job"):
            with self.subTest(case=case):
                self.assertRegex(section, rf"(?m)^\| {re.escape(case)} \|")
        self.assertIn("Resource not accessible by integration", section)
        self.assertIn("tools/runner_decision.py", section)
        self.assertIn("tests/test_runner_availability.py", section)
        self.assertIn("### Manual recovery", section)

    def test_the_result_job_of_the_guide_passes_the_required_check_rule(self) -> None:
        text = GUIDE.read_text(encoding="utf-8")
        snippet = re.search(r"```yaml\n(result:\n.*?)```", text, re.S)
        assert snippet is not None
        document = {"jobs": load_text(snippet.group(1))}  # type: ignore[no-untyped-call]
        self.assertEqual(required_check_problems({"guide": document},
                                                 {"Repository integrity"}), [])


if __name__ == "__main__":
    unittest.main()
