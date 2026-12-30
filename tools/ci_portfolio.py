#!/usr/bin/env python3
"""Simulate the GitHub Actions cost of several repositories under runner scenarios.

The tool reads the exports that tools/ci_usage.py writes with --export, or
reads repositories live, and works per job: each job a runner picked up keeps
its workflow, name, runner class and running time. A scenario file moves named
jobs between the runner classes of docs/repo_governance/RUNNERS.md and scales
their time and number by stated factors; the tool then bills each job again,
rounded up to the whole minute, and prices it with tools/ci_prices.json.

Figures are scaled to 30 days, so that windows of different lengths add up.
The included amount of the account's plan is applied once, to the portfolio
total, never per repository. Standard GitHub-hosted runners are free in public
repositories; a scenario says whether it keeps each repository's visibility or
treats every repository as private. Local costs of self-hosted runners, when
given, are reported in their own section and never added to GitHub charges.

It is read-only: a live read makes GET requests only, with a token that needs
"actions: read" and "contents: read" (docs/repo_governance/CI_USAGE.md).
"""

from __future__ import annotations

import argparse
import datetime as dt
import fnmatch
import json
import os
import re
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import ci_usage

DEFAULT_SCENARIOS = Path(__file__).resolve().with_name("ci_scenarios")
DAYS = 30
TARGETS = ("A", "B", "C", "D")
HOSTED = ("A", "D")
# The price class a job takes when a scenario moves it to a hosted class.
TARGET_SKU = {"A": "linux_slim", "D": "linux"}
SCENARIO_KEYS = {"name", "description", "visibility", "moves", "assumptions"}
MOVE_KEYS = {"workflow", "job", "branch", "event", "to", "duration_factor", "run_share", "sku"}
REPOSITORY = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")


# ---------------------------------------------------------------------------
# Reading.

def job_records(data: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Every job of an export that a runner picked up, with what a scenario needs."""
    if data.get("schema_version") != ci_usage.SCHEMA_VERSION:
        raise ValueError(f"{data.get('repository')}: unsupported export schema "
                         f"{data.get('schema_version')!r}")
    records = []
    for run in data["runs"]:
        workflow = ci_usage.workflow_key(run).rsplit("/", 1)[-1]
        for job in run.get("jobs") or []:
            seconds = ci_usage.job_seconds(job)
            if seconds is None:
                continue
            labels = job.get("labels") or []
            records.append({"workflow": workflow, "job": str(job.get("name") or ""),
                            "branch": str(run.get("head_branch") or ""),
                            "event": str(run.get("event") or ""),
                            "class": ci_usage.runner_class(labels),
                            "sku": ci_usage.sku(labels), "seconds": seconds,
                            "conclusion": job.get("conclusion")})
    return records


def unfinished(data: Mapping[str, Any]) -> dict[str, Any] | None:
    """The runs and jobs of an export that had not finished when it was read, or
    None. Their jobs have no known time, so the figures leave them out."""
    runs = jobs = 0
    for run in data["runs"]:
        open_jobs = sum(ci_usage.job_state(job) == "unfinished" for job in run.get("jobs") or [])
        if run.get("status") != "completed" or open_jobs:
            runs += 1
            jobs += open_jobs
    if not runs:
        return None
    return {"repository": data["repository"], "unfinished_runs": runs, "unfinished_jobs": jobs}


def window_days(data: Mapping[str, Any]) -> int:
    since, until = dt.date.fromisoformat(data["since"]), dt.date.fromisoformat(data["until"])
    if until < since:
        raise ValueError(f"{data['repository']}: the export ends ({until}) before it "
                         f"starts ({since})")
    return (until - since).days + 1


def load_sources(items: Sequence[str], since: dt.date | None, until: dt.date,
                 export_dir: Path | None, workers: int) -> tuple[list[dict[str, Any]],
                                                                 list[dict[str, str]]]:
    """The exports named, read from files or live; a repository that cannot be
    read is listed with its error instead of failing the whole portfolio."""
    datas: list[dict[str, Any]] = []
    unreadable: list[dict[str, str]] = []
    token = os.environ.get("GITHUB_TOKEN", "")
    for item in items:
        path = Path(item)
        if path.is_file():
            datas.append(json.loads(path.read_text(encoding="utf-8")))
            continue
        if not REPOSITORY.fullmatch(item):
            raise ValueError(f"{item}: neither an export file nor owner/name")
        if not token:
            raise RuntimeError(f"reading {item} requires GITHUB_TOKEN")
        if since is None:
            raise ValueError(f"reading {item} requires --since")
        try:
            data = ci_usage.collect(ci_usage.http_get(token), item, since, until, workers)
        except RuntimeError as error:
            unreadable.append({"repository": item, "error": str(error)})
            continue
        if export_dir is not None:
            export_dir.mkdir(parents=True, exist_ok=True)
            target = export_dir / f"{item.replace('/', '__')}.json"
            target.write_text(json.dumps(data) + "\n", encoding="utf-8")
        datas.append(data)
    return datas, unreadable


# ---------------------------------------------------------------------------
# Scenarios.

def check_move(name: str, index: int, move: Mapping[str, Any]) -> None:
    where = f"scenario {name!r}, move {index}"
    unknown = set(move) - MOVE_KEYS
    if unknown:
        raise ValueError(f"{where}: unknown keys {sorted(unknown)}")
    if not isinstance(move.get("workflow"), str) or not move["workflow"]:
        raise ValueError(f"{where}: 'workflow' must name a workflow file or pattern")
    re.compile(str(move.get("job", ".*")))
    if not isinstance(move.get("branch", "*"), str):
        raise ValueError(f"{where}: 'branch' is a branch name pattern")
    events = move.get("event", [])
    if not isinstance(events, list) or not all(isinstance(item, str) for item in events):
        raise ValueError(f"{where}: 'event' is a list of event names")
    if move.get("to") not in TARGETS:
        raise ValueError(f"{where}: 'to' must be one of {', '.join(TARGETS)}")
    factor = move.get("duration_factor", 1.0)
    if not isinstance(factor, (int, float)) or isinstance(factor, bool) or factor <= 0:
        raise ValueError(f"{where}: 'duration_factor' must be a number above 0")
    share = move.get("run_share", 1.0)
    if (not isinstance(share, (int, float)) or isinstance(share, bool)
            or not 0 < share <= 1):
        raise ValueError(f"{where}: 'run_share' must be above 0 and at most 1")
    sku = move.get("sku")
    if sku is not None and (move["to"] != "D" or sku not in ci_usage.SKUS
                            or sku in ("self_hosted", "unknown")):
        raise ValueError(f"{where}: 'sku' names a GitHub-hosted price class for a move to D")


def load_scenario(path: Path) -> dict[str, Any]:
    scenario = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(scenario, dict):
        raise ValueError(f"{path}: a scenario is a JSON object")
    unknown = set(scenario) - SCENARIO_KEYS
    if unknown:
        raise ValueError(f"{path}: unknown keys {sorted(unknown)}")
    name = scenario.get("name")
    if not isinstance(name, str) or not name:
        raise ValueError(f"{path}: the scenario has no name")
    if scenario.get("visibility") not in ("actual", "private"):
        raise ValueError(f"{path}: 'visibility' must be 'actual' or 'private'")
    assumptions = scenario.get("assumptions")
    if (not isinstance(assumptions, list) or not assumptions
            or not all(isinstance(item, str) and item for item in assumptions)):
        raise ValueError(f"{path}: a scenario states its assumptions as a list of sentences")
    moves = scenario.get("moves", [])
    if not isinstance(moves, list):
        raise ValueError(f"{path}: 'moves' is a list")
    for index, move in enumerate(moves, 1):
        if not isinstance(move, dict):
            raise ValueError(f"{path}: move {index} is not an object")
        check_move(name, index, move)
    return dict(scenario, moves=moves)


def matching_move(scenario: Mapping[str, Any],
                  record: Mapping[str, Any]) -> Mapping[str, Any] | None:
    """The first move that matches the job's workflow file, name, branch and event."""
    moves: list[Mapping[str, Any]] = scenario["moves"]
    for move in moves:
        if (fnmatch.fnmatchcase(record["workflow"].lower(), move["workflow"].lower())
                and re.fullmatch(str(move.get("job", ".*")), record["job"], re.IGNORECASE)
                and fnmatch.fnmatchcase(record["branch"], str(move.get("branch", "*")))
                and (not move.get("event") or record["event"] in move["event"])):
            return move
    return None


def placed(scenario: Mapping[str, Any], repository: str,
           record: Mapping[str, Any]) -> tuple[str, str, float, float]:
    """The class, price class, seconds and run share of a job under a scenario.
    A move of Excel work (class C) to a GitHub-hosted class is refused."""
    move = matching_move(scenario, record)
    if move is None:
        return record["class"], record["sku"], record["seconds"], 1.0
    target = str(move["to"])
    if record["class"] == "C" and target in HOSTED:
        raise ValueError(
            f"scenario {scenario['name']!r} moves the Excel job {record['job']!r} of "
            f"{repository} ({record['workflow']}) to class {target}: no GitHub-hosted "
            "runner has Excel")
    if target in HOSTED:
        sku = str(move.get("sku") or (record["sku"] if record["class"] == target
                                      else TARGET_SKU[target]))
    else:
        sku = "self_hosted"
    seconds = record["seconds"] * float(move.get("duration_factor", 1.0))
    return target, sku, seconds, float(move.get("run_share", 1.0))


def simulate(scenario: Mapping[str, Any], datas: Sequence[Mapping[str, Any]],
             prices: Mapping[str, Any]) -> dict[str, Any]:
    """The 30-day minutes and cost of every repository under one scenario."""
    rates = prices["per_minute"]
    equivalents = prices.get("hosted_equivalent") or {}
    repositories = []
    for data in datas:
        scale = DAYS / window_days(data)
        private = bool(data["private"]) or scenario["visibility"] == "private"
        minutes: dict[str, float] = dict.fromkeys(ci_usage.CLASSES, 0.0)
        sku_minutes: dict[str, float] = {}
        for record in job_records(data):
            target, sku, seconds, share = placed(scenario, data["repository"], record)
            billed = ci_usage.billed_minutes(seconds) * share * scale
            minutes[target] += billed
            if target in HOSTED:
                sku_minutes[sku] = sku_minutes.get(sku, 0.0) + billed
        list_cost = sum(count * float(rates.get(sku, 0.0)) for sku, count in sku_minutes.items())
        avoided = sum(minutes[name] * float(rates[equivalents[name]])
                      for name in ci_usage.SELF_HOSTED_CLASSES if equivalents.get(name))
        repositories.append({
            "repository": data["repository"],
            "private_in_scenario": private,
            "days_read": window_days(data),
            "class_minutes": {name: round(minutes[name], 1) for name in ci_usage.CLASSES},
            "list_cost": round(list_cost, 2),
            "github_cost": round(list_cost if private else 0.0, 2),
            "avoided_cost": round(avoided, 2),
        })
    return totals(scenario, repositories, prices)


def totals(scenario: Mapping[str, Any], repositories: list[dict[str, Any]],
           prices: Mapping[str, Any]) -> dict[str, Any]:
    """Portfolio totals, with the plan's included amount applied once."""
    included = float((prices.get("included") or {}).get("monthly", 0.0))
    gross = sum(row["github_cost"] for row in repositories)
    return {
        "name": scenario["name"],
        "description": scenario.get("description", ""),
        "visibility": scenario["visibility"],
        "assumptions": list(scenario["assumptions"]),
        "moves": list(scenario["moves"]),
        "repositories": repositories,
        "class_minutes": {name: round(sum(row["class_minutes"][name] for row in repositories), 1)
                          for name in ci_usage.CLASSES},
        "list_cost": round(sum(row["list_cost"] for row in repositories), 2),
        "github_cost_before_included": round(gross, 2),
        "included_amount": included,
        "github_cost_after_included": round(max(0.0, gross - included), 2),
        "avoided_cost": round(sum(row["avoided_cost"] for row in repositories), 2),
    }


# ---------------------------------------------------------------------------
# Local costs.

def load_local_costs(path: Path) -> dict[str, Any]:
    costs = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(costs, dict) or not isinstance(costs.get("currency"), str):
        raise ValueError(f"{path}: local costs name their currency")
    items = costs.get("per_month")
    if not isinstance(items, dict) or not items:
        raise ValueError(f"{path}: local costs list their monthly amounts in 'per_month'")
    for name, value in items.items():
        if not isinstance(value, (int, float)) or isinstance(value, bool) or value < 0:
            raise ValueError(f"{path}: invalid monthly amount {name!r}: {value!r}")
    assumptions = costs.get("assumptions", [])
    if not isinstance(assumptions, list) or not all(isinstance(a, str) for a in assumptions):
        raise ValueError(f"{path}: 'assumptions' is a list of sentences")
    return {"currency": costs["currency"], "per_month": dict(items),
            "total": round(sum(float(value) for value in items.values()), 2),
            "assumptions": list(assumptions)}


# ---------------------------------------------------------------------------
# Writing.

def money(value: float, currency: str) -> str:
    return f"{value:,.2f} {currency}"


def scenario_lines(result: Mapping[str, Any], currency: str) -> list[str]:
    visibility = ("every repository treated as private" if result["visibility"] == "private"
                  else "each repository keeps its visibility")
    lines = ["", f"## Scenario: {result['name']}", ""]
    if result["description"]:
        lines += [result["description"], ""]
    lines += [f"Assumptions ({visibility}):", ""]
    lines += [f"- {item}" for item in result["assumptions"]]
    for move in result["moves"]:
        where = f"Jobs `{move.get('job', '.*')}` of `{move['workflow']}`"
        if move.get("branch"):
            where += f" on branches `{move['branch']}`"
        if move.get("event"):
            where += f" from {', '.join(move['event'])}"
        lines.append(f"- {where} run in class {move['to']}, time "
                     f"x{move.get('duration_factor', 1.0)}, runs x{move.get('run_share', 1.0)}.")
    minutes = result["class_minutes"]
    lines += [
        "",
        f"- Minutes per 30 days by class: A {minutes['A']:,.0f}, B {minutes['B']:,.0f}, "
        f"C {minutes['C']:,.0f}, D {minutes['D']:,.0f}, unknown {minutes['unknown']:,.0f} "
        "(unknown minutes are not priced)",
        f"- GitHub charges before the included amount: "
        f"{money(result['github_cost_before_included'], currency)}",
        f"- Included amount, applied once: {money(result['included_amount'], currency)}",
        f"- GitHub charges after it: {money(result['github_cost_after_included'], currency)}",
        f"- List cost if every repository were private, before the included amount: "
        f"{money(result['list_cost'], currency)}",
        f"- GitHub-hosted cost avoided by class B: {money(result['avoided_cost'], currency)}",
        "", "| Repository | Private here | Days read | A min | B min | C min | D min "
        "| GitHub charges |", "| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |"]
    for row in result["repositories"]:
        m = row["class_minutes"]
        lines.append(f"| `{row['repository']}` | {'yes' if row['private_in_scenario'] else 'no'} "
                     f"| {row['days_read']} | {m['A']:,.0f} | {m['B']:,.0f} | {m['C']:,.0f} "
                     f"| {m['D']:,.0f} | {money(row['github_cost'], currency)} |")
    return lines


def markdown(report: Mapping[str, Any]) -> str:
    prices, currency = report["prices"], report["prices"]["currency"]
    included = prices.get("included") or {}
    lines = [
        "# Actions cost of the portfolio", "",
        f"- Repositories covered: {', '.join(f'`{name}`' for name in report['covered'])}",
    ]
    if report["provisional"]:
        lines.append("- **Provisional**: runs had not finished when they were read in " + "; ".join(
            f"`{item['repository']}` ({item['unfinished_runs']} runs, {item['unfinished_jobs']} "
            "unfinished jobs)" for item in report["provisional"])
            + ". Their unfinished jobs are left out of every figure; read the window again "
            "once they end.")
    if report["unreadable"]:
        lines.append("- Not readable: " + "; ".join(
            f"`{item['repository']}` ({item['error']})" for item in report["unreadable"]))
    lines += [
        f"- Figures are scaled to {DAYS} days from each repository's window.",
        f"- Prices from {prices['source']}, retrieved {prices['retrieved']}.",
        f"- Included amount: {money(float(included.get('monthly', 0.0)), currency)} a month "
        f"({included.get('plan', 'no plan given')}), applied once to the portfolio total.",
        "- Artifact storage and the Actions cache are not included.",
    ]
    for result in report["scenarios"]:
        lines += scenario_lines(result, currency)
    local = report.get("local_costs")
    if local:
        lines += ["", "## Local costs", "",
                  "Costs of running self-hosted runners. They are not GitHub charges and are "
                  "not added to any figure above.", ""]
        lines += [f"- {name}: {money(float(value), local['currency'])} a month"
                  for name, value in local["per_month"].items()]
        lines.append(f"- Total: {money(local['total'], local['currency'])} a month")
        lines += [f"- {item}" for item in local["assumptions"]]
    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------------------
# Command line.

def parse_args(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("sources", nargs="+",
                        help="export files written by ci_usage.py --export, or owner/name "
                             "to read live with GITHUB_TOKEN")
    parser.add_argument("--scenario", type=Path, nargs="+",
                        help="scenario files (default: every file of tools/ci_scenarios)")
    parser.add_argument("--since", type=dt.date.fromisoformat,
                        help="first day of runs to read live, YYYY-MM-DD (UTC)")
    parser.add_argument("--until", type=dt.date.fromisoformat,
                        help="last day of runs to read live, YYYY-MM-DD (UTC); default today")
    parser.add_argument("--export-dir", type=Path,
                        help="also write each export read live to this folder")
    parser.add_argument("--prices", type=Path, default=ci_usage.DEFAULT_PRICES)
    parser.add_argument("--local-costs", type=Path,
                        help="monthly local costs of self-hosted runners (JSON)")
    parser.add_argument("--output-dir", type=Path, default=Path("test-results/ci-portfolio"))
    parser.add_argument("--workers", type=int, default=4, help="parallel job reads (default 4)")
    args = parser.parse_args(argv)
    args.until = args.until or dt.datetime.now(dt.UTC).date()
    if args.since and args.until < args.since:
        parser.error("--until is before --since")
    args.scenario = args.scenario or sorted(DEFAULT_SCENARIOS.glob("*.json"))
    return args


def build(args: argparse.Namespace) -> dict[str, Any]:
    prices = ci_usage.load_prices(args.prices)
    scenarios = [load_scenario(path) for path in args.scenario]
    if not scenarios:
        raise ValueError("no scenario file given")
    datas, unreadable = load_sources(args.sources, args.since, args.until, args.export_dir,
                                     args.workers)
    if not datas:
        raise RuntimeError("no repository could be read")
    report: dict[str, Any] = {
        "prices": {name: prices[name] for name in ("source", "retrieved", "currency")}
        | {"included": prices.get("included") or {}},
        "covered": [data["repository"] for data in datas],
        "unreadable": unreadable,
        "provisional": [item for item in map(unfinished, datas) if item],
        "scenarios": [simulate(scenario, datas, prices) for scenario in scenarios],
    }
    if args.local_costs:
        report["local_costs"] = load_local_costs(args.local_costs)
    return report


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        report = build(args)
        args.output_dir.mkdir(parents=True, exist_ok=True)
        (args.output_dir / "portfolio.json").write_text(json.dumps(report, indent=2) + "\n",
                                                        encoding="utf-8")
        text = markdown(report)
        (args.output_dir / "portfolio.md").write_text(text, encoding="utf-8")
    except (OSError, RuntimeError, ValueError, KeyError, TypeError, re.error) as error:
        print(f"ERROR: {error}", file=sys.stderr)
        return 2
    print(text, end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
