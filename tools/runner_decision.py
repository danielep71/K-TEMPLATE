#!/usr/bin/env python3
"""Decide, before a job starts, which runner class it runs on.

A small GitHub-hosted job runs this once per run and passes the result to the
work job, so that no workload runs twice. The decision follows the execution
profile, the trust rule and the workload's eligibility for a GitHub-hosted
fallback (docs/repo_governance/RUNNERS.md, "Availability and recovery"):

- GITHUB_HOSTED, also when no profile is set: eligible work runs on class D;
  work that needs a self-hosted runner does not run, and the job fails.
- An event the trust rule refuses never reaches a self-hosted runner.
- A required check never waits for a self-hosted runner in the default and
  HYBRID profiles.
- Excel work (class C) is never eligible: it waits for its runner or fails,
  and never moves to a GitHub-hosted runner.
- A fallback is opt-in. With it, eligible work runs on class D whenever the
  runner is not known to be online, and the summary says so.

The job token cannot read a repository's runners (HTTP 403, recorded in the
guide), so in a real run the runner state is "unknown". Every path writes one
summary line with the class chosen and the reason, and a path that cannot run
fails. GitHub then skips the work job, and a skipped job reports success, so
the work job never carries a required check's name: a GitHub-hosted result
job that runs always and fails unless both jobs succeeded carries it.
"""

from __future__ import annotations

import argparse
import json
import os
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

PROFILES = ("GITHUB_HOSTED", "HYBRID", "SELF_HOSTED_PREFERRED")
STATES = ("online", "offline", "busy", "unknown")
LABELS: dict[str, str | list[str]] = {
    "B": ["self-hosted", "linux", "x64", "k-ci"],
    "C": ["self-hosted", "windows", "x64", "excel"],
    "D": "ubuntu-24.04",
}


@dataclass(frozen=True)
class Decision:
    runner_class: str | None
    reason: str

    @property
    def runs(self) -> bool:
        return self.runner_class is not None

    @property
    def labels(self) -> str | list[str] | None:
        return LABELS[self.runner_class] if self.runner_class else None


def hosted_or_fail(eligible: bool, reason: str) -> Decision:
    """Class D for eligible work; otherwise no class, so the job fails."""
    if eligible:
        return Decision("D", f"{reason}; runs GitHub-hosted")
    return Decision(None, f"{reason}; this work cannot run GitHub-hosted, so it does not run")


def decide(profile: str, workload: str, eligible: bool, trusted: bool, required: bool,
           state: str, fallback: bool) -> Decision:
    """The class a job runs on, or none when it cannot run where it may go."""
    eligible = eligible and workload != "C"
    profile = profile.strip() or "GITHUB_HOSTED"
    if workload not in ("B", "C"):
        return Decision(None, f"workload class {workload!r} is not B or C; decision unreadable")
    if profile not in PROFILES or state not in STATES:
        return hosted_or_fail(eligible, f"profile {profile!r} or runner state {state!r} is "
                                        "not recognised; decision unreadable")
    if not trusted:
        return hosted_or_fail(eligible, "the trust rule refuses this event")
    if profile == "GITHUB_HOSTED":
        return hosted_or_fail(eligible, "profile GITHUB_HOSTED uses no self-hosted runner")
    if required and profile == "HYBRID":
        return hosted_or_fail(eligible, "a required check never waits for a self-hosted "
                                        "runner in profile HYBRID")
    if state == "online":
        return Decision(workload, f"profile {profile}, runner online")
    if fallback and eligible:
        return Decision("D", f"profile {profile}, runner {state}; fallback runs it "
                             "GitHub-hosted, billed as class D minutes")
    why = ("Excel work never moves" if workload == "C"
           else "fallback disabled" if not fallback else "work not eligible for fallback")
    return Decision(workload, f"profile {profile}, runner {state}; waits for it ({why})")


def summary_line(job: str, decision: Decision) -> str:
    if decision.runs:
        return (f"Runner decision for {job}: class {decision.runner_class} "
                f"({json.dumps(decision.labels)}). Reason: {decision.reason}.")
    return f"Runner decision for {job}: not run. Reason: {decision.reason}."


def boolean(text: str) -> bool:
    if text not in ("true", "false"):
        raise argparse.ArgumentTypeError("expected true or false")
    return text == "true"


def parse_args(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--job", required=True, help="the work job's name, for the summary")
    parser.add_argument("--profile", default="",
                        help="execution profile; empty means GITHUB_HOSTED")
    parser.add_argument("--workload", required=True,
                        help="the self-hosted class the work needs: B or C")
    parser.add_argument("--eligible", type=boolean, required=True,
                        help="true when the guide marks the work eligible to run GitHub-hosted")
    parser.add_argument("--trusted", type=boolean, required=True,
                        help="the trust rule's verdict for this event")
    parser.add_argument("--required", type=boolean, required=True,
                        help="true when the work job is a required status check")
    parser.add_argument("--runner-state", default="unknown",
                        help="online, offline, busy or unknown (the default)")
    parser.add_argument("--fallback", type=boolean, default=False,
                        help="true to allow a GitHub-hosted fallback (default false)")
    return parser.parse_args(argv)


def write(variable: str, text: str) -> None:
    target = os.environ.get(variable)
    if target:
        with Path(target).open("a", encoding="utf-8") as handle:
            handle.write(text + "\n")


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)
    decision = decide(args.profile, args.workload, args.eligible, args.trusted, args.required,
                      args.runner_state, args.fallback)
    line = summary_line(args.job, decision)
    print(line)
    write("GITHUB_STEP_SUMMARY", line)
    if not decision.runs:
        return 1
    write("GITHUB_OUTPUT", f"runner={json.dumps(decision.labels)}")
    write("GITHUB_OUTPUT", f"class={decision.runner_class}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
