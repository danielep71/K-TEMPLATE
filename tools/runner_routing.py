#!/usr/bin/env python3
"""Check the runner routing of the workflows against the reviewed allowlist.

`.github/runner-classes.json` maps each runner class to its fixed labels and
lists the jobs that may move from their GitHub-hosted class to a self-hosted
class, and in which execution profiles. A listed job selects its runner with
one `runs-on` expression, generated here, that reads only the repository
variable of the profile and the trust rule of the event:

    contains(<profiles>, vars.<variable>) && (<trust gate>) && <labels> || <hosted>

With the variable unset, an unknown profile or an event the trust rule
refuses, the expression gives the job's GitHub-hosted label. No file is read
when a workflow runs, so a pull request that edits the allowlist does not
change the routing of its own run. A job that may move also starts with a
step, generated here, that writes its profile and class to the job summary.

Run with no arguments to check the allowlist and the workflows; `--show`
prints the `runs-on` and the first step each listed job must carry. The
allowlist is a contract: an invalid file fails, it never falls back.
"""

from __future__ import annotations

import argparse
import json
import math
import re
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
ALLOWLIST = ROOT / ".github/runner-classes.json"
WORKFLOWS = ROOT / ".github/workflows"
PROFILES = ("GITHUB_HOSTED", "HYBRID", "SELF_HOSTED_PREFERRED")
MOVING_PROFILES = PROFILES[1:]
CLASSES = ("A", "B", "C", "D")
HOSTED_CLASSES = ("A", "D")
# The trust rule of docs/repo_governance/RUNNERS.md: a pull request runs on a
# self-hosted runner only from a branch of this repository, opened by a
# person, in a private repository. Every other trusted event passes.
TRUST_GATE = (
    "github.event_name != 'pull_request' || "
    "(github.event.pull_request.head.repo.full_name == github.repository && "
    "github.event.pull_request.user.type != 'Bot' && "
    "github.event.repository.private)"
)
SUMMARY_STEP_NAME = "Record the runner class"
SUMMARY_SCRIPT = """\
profile="${PROFILE:-GITHUB_HOSTED}"
upper="${profile^^}"
if [ "$RUNNER_ENVIRONMENT" = self-hosted ]; then
  line="class $SELF_HOSTED_CLASS, self-hosted: profile $upper moves this job and the trust rule accepts this event"
elif [[ " $MOVES_IN " == *" $upper "* ]]; then
  line="class $HOSTED_CLASS, GitHub-hosted: profile $upper moves this job, but the trust rule refuses this event"
elif [[ " GITHUB_HOSTED HYBRID SELF_HOSTED_PREFERRED " == *" $upper "* ]]; then
  line="class $HOSTED_CLASS, GitHub-hosted: profile $upper does not move this job"
else
  line="class $HOSTED_CLASS, GitHub-hosted: profile $profile is not recognised, so the job stays GitHub-hosted"
fi
echo "Runner for $GITHUB_JOB: $line." | tee -a "$GITHUB_STEP_SUMMARY"
"""


class AllowlistError(ValueError):
    """The allowlist is missing, not JSON, or breaks its schema."""


@dataclass(frozen=True)
class Route:
    workflow: str
    job: str
    hosted: str
    moves_to: str
    profiles: tuple[str, ...]


@dataclass(frozen=True)
class Allowlist:
    variable: str
    classes: dict[str, str | tuple[str, ...]]
    routes: tuple[Route, ...]

    def route(self, workflow: str, job: str) -> Route | None:
        return next((item for item in self.routes
                     if (item.workflow, item.job) == (workflow, job)), None)


def require(condition: bool, message: str) -> None:
    if not condition:
        raise AllowlistError(message)


def parse(text: str) -> Allowlist:
    """The allowlist in ``text``, or AllowlistError naming what is wrong."""
    try:
        data = json.loads(text)
    except json.JSONDecodeError as error:
        raise AllowlistError(f"not valid JSON: {error}") from error
    require(isinstance(data, dict), "the top level must be an object")
    require(set(data) <= {"note", "variable", "classes", "jobs"}
            and {"variable", "classes", "jobs"} <= set(data),
            "the keys must be variable, classes, jobs and an optional note")
    variable = data["variable"]
    require(isinstance(variable, str) and re.fullmatch(r"[A-Z][A-Z0-9_]*", variable) is not None,
            "variable must be an upper-case repository variable name")
    raw = data["classes"]
    require(isinstance(raw, dict) and set(raw) == set(CLASSES),
            f"classes must name exactly {', '.join(CLASSES)}")
    classes: dict[str, str | tuple[str, ...]] = {}
    for name in CLASSES:
        labels = raw[name]
        if name in HOSTED_CLASSES:
            require(isinstance(labels, str) and re.fullmatch(r"[a-z0-9][a-z0-9.-]*", labels)
                    is not None, f"class {name} must be one GitHub-hosted image label")
            classes[name] = labels
        else:
            require(isinstance(labels, list) and len(labels) >= 2
                    and all(isinstance(label, str) and re.fullmatch(r"[a-z0-9][a-z0-9_.-]*",
                                                                     label) for label in labels)
                    and labels[0] == "self-hosted" and len(set(labels)) == len(labels),
                    f"class {name} must be a list of distinct labels starting with self-hosted")
            classes[name] = tuple(labels)
    require(isinstance(data["jobs"], list), "jobs must be a list")
    routes = []
    for index, entry in enumerate(data["jobs"], 1):
        where = f"job entry {index}"
        require(isinstance(entry, dict)
                and set(entry) == {"workflow", "job", "class", "moves_to", "profiles"},
                f"{where} must have exactly workflow, job, class, moves_to and profiles")
        require(isinstance(entry["workflow"], str)
                and re.fullmatch(r"[\w.-]+\.ya?ml", entry["workflow"]) is not None,
                f"{where}: workflow must be a file name in .github/workflows")
        require(isinstance(entry["job"], str) and re.fullmatch(r"[\w-]+", entry["job"])
                is not None, f"{where}: job must be a job id")
        require(entry["class"] in HOSTED_CLASSES, f"{where}: class must be A or D")
        require(entry["moves_to"] != "C",
                f"{where}: Excel work (class C) never runs GitHub-hosted, so it is not routed; "
                "its job names its labels literally")
        require(entry["moves_to"] == "B", f"{where}: moves_to must be B")
        profiles = entry["profiles"]
        require(isinstance(profiles, list) and bool(profiles)
                and len(set(map(str, profiles))) == len(profiles)
                and set(profiles) <= set(MOVING_PROFILES),
                f"{where}: profiles must be distinct values of {', '.join(MOVING_PROFILES)}")
        routes.append(Route(entry["workflow"], entry["job"], entry["class"], entry["moves_to"],
                            tuple(name for name in MOVING_PROFILES if name in profiles)))
    keys = [(item.workflow, item.job) for item in routes]
    require(len(set(keys)) == len(keys), "a job is listed twice")
    return Allowlist(variable, classes, tuple(routes))


def load(path: Path = ALLOWLIST) -> Allowlist:
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as error:
        raise AllowlistError(f"{path.name} cannot be read: {error}") from error
    return parse(text)


def compact_json(value: Any) -> str:
    return json.dumps(value, separators=(",", ":"))


def expression(allowlist: Allowlist, route: Route) -> str:
    """The runs-on expression of a listed job."""
    labels = allowlist.classes[route.moves_to]
    hosted = allowlist.classes[route.hosted]
    return (f"${{{{ contains(fromJSON('{compact_json(list(route.profiles))}'), "
            f"vars.{allowlist.variable}) && ({TRUST_GATE}) && "
            f"fromJSON('{compact_json(list(labels))}') || '{hosted}' }}}}")


def summary_step(allowlist: Allowlist, route: Route) -> dict[str, Any]:
    """The first step of a listed job: it writes the profile and class to the summary."""
    return {
        "name": SUMMARY_STEP_NAME,
        "env": {
            "PROFILE": f"${{{{ vars.{allowlist.variable} }}}}",
            "MOVES_IN": " ".join(route.profiles),
            "HOSTED_CLASS": route.hosted,
            "SELF_HOSTED_CLASS": route.moves_to,
        },
        "run": SUMMARY_SCRIPT,
    }


def compact(text: Any) -> str:
    return " ".join(str(text).split())


def workflow_problems(allowlist: Allowlist, documents: dict[str, Any]) -> list[str]:
    """Every listed job whose runs-on or first step differs from the generated
    ones, and every unlisted job that reads the profile variable. A workflow a
    repository has deleted is skipped with its entries."""
    problems = []
    for route in allowlist.routes:
        document = documents.get(route.workflow)
        if document is None:
            continue
        job = ((document or {}).get("jobs") or {}).get(route.job)
        where = f"{route.workflow} job {route.job}"
        if not isinstance(job, dict):
            problems.append(f"{where}: listed in the allowlist, but the workflow has no such job")
            continue
        if compact(job.get("runs-on")) != compact(expression(allowlist, route)):
            problems.append(f"{where}: runs-on is not the expression of the allowlist; "
                            "run tools/runner_routing.py --show")
        steps = job.get("steps") or [{}]
        first, wanted = steps[0], summary_step(allowlist, route)
        if not (isinstance(first, dict) and set(first) == set(wanted)
                and first.get("name") == wanted["name"] and first.get("env") == wanted["env"]
                and str(first.get("run", "")).strip() == wanted["run"].strip()):
            problems.append(f"{where}: the first step is not the summary step of the allowlist; "
                            "run tools/runner_routing.py --show")
    variable = re.compile(rf"\bvars\s*\.\s*{allowlist.variable}\b")
    for workflow, document in sorted(documents.items()):
        for job_id, job in ((document or {}).get("jobs") or {}).items():
            if (allowlist.route(workflow, job_id) is None and isinstance(job, dict)
                    and variable.search(json.dumps(job.get("runs-on")))):
                problems.append(f"{workflow} job {job_id}: routes by the profile but is not in "
                                "the allowlist")
    return problems


# A small evaluator of the GitHub expression subset the routing uses, so that
# tests can run the very expression of a workflow against a simulated event.

TOKEN = re.compile(r"\s*(?:(?P<string>'(?:[^']|'')*')|(?P<number>\d+(?:\.\d+)?)"
                   r"|(?P<op>&&|\|\||==|!=|[!(),])|(?P<name>[A-Za-z_][\w-]*(?:\.[A-Za-z_*][\w-]*)*))")


def tokens(text: str) -> list[tuple[str, str]]:
    found, position = [], 0
    text = text.strip()
    while position < len(text):
        match = TOKEN.match(text, position)
        if not match or match.end() == position:
            raise ValueError(f"cannot read the expression at {text[position:position + 20]!r}")
        kind = match.lastgroup or ""
        found.append((kind, match.group(kind)))
        position = match.end()
    return found


def truthy(value: Any) -> bool:
    if isinstance(value, float) and math.isnan(value):
        return False
    return value not in (None, False, 0, "")


def number(value: Any) -> float:
    if value is None:
        return 0.0
    if isinstance(value, bool):
        return float(value)
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        try:
            return float(value.strip() or 0)
        except ValueError:
            return math.nan
    return math.nan


def equal(left: Any, right: Any) -> bool:
    if isinstance(left, str) and isinstance(right, str):
        return left.casefold() == right.casefold()
    if type(left) is type(right) and not isinstance(left, (int, float)):
        return bool(left == right)
    return number(left) == number(right)


class Evaluator:
    def __init__(self, text: str, context: dict[str, Any]) -> None:
        self.items = tokens(text)
        self.index = 0
        self.context = context

    def peek(self) -> str | None:
        return self.items[self.index][1] if self.index < len(self.items) else None

    def take(self, value: str | None = None) -> tuple[str, str]:
        if self.index >= len(self.items) or (value and self.items[self.index][1] != value):
            raise ValueError(f"expected {value!r} at token {self.index}")
        self.index += 1
        return self.items[self.index - 1]

    def run(self) -> Any:
        value = self.disjunction()
        if self.index != len(self.items):
            raise ValueError(f"unexpected {self.peek()!r}")
        return value

    def disjunction(self) -> Any:
        value = self.conjunction()
        while self.peek() == "||":
            self.take()
            right = self.conjunction()
            value = value if truthy(value) else right
        return value

    def conjunction(self) -> Any:
        value = self.comparison()
        while self.peek() == "&&":
            self.take()
            right = self.comparison()
            value = right if truthy(value) else value
        return value

    def comparison(self) -> Any:
        value = self.unary()
        while self.peek() in ("==", "!="):
            operator = self.take()[1]
            right = self.unary()
            value = equal(value, right) == (operator == "==")
        return value

    def unary(self) -> Any:
        if self.peek() == "!":
            self.take()
            return not truthy(self.unary())
        return self.primary()

    def primary(self) -> Any:
        kind, text = self.take()
        if text == "(":
            value = self.disjunction()
            self.take(")")
            return value
        if kind == "string":
            return text[1:-1].replace("''", "'")
        if kind == "number":
            return float(text)
        if kind != "name":
            raise ValueError(f"unexpected {text!r}")
        if self.peek() == "(":
            self.take("(")
            arguments = []
            while self.peek() != ")":
                arguments.append(self.disjunction())
                if self.peek() == ",":
                    self.take(",")
            self.take(")")
            return self.call(text, arguments)
        if text in ("true", "false", "null"):
            return {"true": True, "false": False, "null": None}[text]
        found: Any = self.context
        for part in text.split("."):
            found = found.get(part) if isinstance(found, dict) else None
        return found

    @staticmethod
    def call(name: str, arguments: list[Any]) -> Any:
        if name.lower() == "fromjson" and len(arguments) == 1:
            return json.loads(str(arguments[0]))
        if name.lower() == "contains" and len(arguments) == 2:
            search, item = arguments
            if isinstance(search, list):
                return any(equal(element, item) for element in search)
            return str(item).casefold() in str(search or "").casefold()
        raise ValueError(f"function {name} is not supported here")


def evaluate(text: str, context: dict[str, Any]) -> Any:
    """The value of a GitHub expression, with or without ${{ }}, in ``context``."""
    match = re.fullmatch(r"\s*\$\{\{(.*)\}\}\s*", text, re.S)
    return Evaluator(match[1] if match else text, context).run()


def event_context(variable: str, profile: str | None, event: str, *, fork: bool = False,
                  bot: bool = False, private: bool = True) -> dict[str, Any]:
    """A simulated context: the profile variable (None when unset) and an event."""
    repository = "owner/repository"
    payload: dict[str, Any] = {"repository": {"private": private}}
    if event == "pull_request":
        payload["pull_request"] = {
            "head": {"repo": {"full_name": "someone/fork" if fork else repository}},
            "user": {"type": "Bot" if bot else "User"},
        }
    return {"vars": {} if profile is None else {variable: profile},
            "github": {"event_name": event, "repository": repository, "event": payload}}


def show(allowlist: Allowlist) -> str:
    lines = []
    for route in allowlist.routes:
        step = summary_step(allowlist, route)
        lines += [f"# {route.workflow} job {route.job}",
                  f"runs-on: {expression(allowlist, route)}",
                  "steps:",
                  f"  - name: {step['name']}",
                  "    env:",
                  *(f"      {key}: {value}" for key, value in step["env"].items()),
                  "    run: |",
                  *(f"      {line}" for line in step["run"].splitlines()), ""]
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--allowlist", type=Path, default=ALLOWLIST)
    parser.add_argument("--show", action="store_true",
                        help="print the runs-on and summary step of every listed job")
    args = parser.parse_args(argv)
    try:
        allowlist = load(args.allowlist)
    except AllowlistError as error:
        print(f"{args.allowlist.name}: {error}", file=sys.stderr)
        return 1
    if args.show:
        print(show(allowlist))
        return 0
    sys.path.insert(0, str(ROOT / "tools"))
    import strict_yaml  # noqa: PLC0415 - loaded only for the check

    documents = {}
    for path in sorted([*WORKFLOWS.glob("*.yml"), *WORKFLOWS.glob("*.yaml")]):
        document = strict_yaml.load(path.read_text(encoding="utf-8"))
        documents[path.name] = document
    problems = workflow_problems(allowlist, documents)
    for problem in problems:
        print(problem, file=sys.stderr)
    print(f"Runner routing: {len(allowlist.routes)} listed job(s), "
          f"{'PASS' if not problems else 'FAIL'}.")
    return 1 if problems else 0


if __name__ == "__main__":
    raise SystemExit(main())
