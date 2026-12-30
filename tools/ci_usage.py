#!/usr/bin/env python3
"""Report GitHub Actions compute and artifact usage per workflow, read-only.

The report reads the Actions REST API, or an export of it written earlier
with --export, and writes JSON, CSV and Markdown under --output-dir. It never
writes to GitHub: every request is a GET, and the token needs only
"actions: read" and "contents: read" (docs/repo_governance/CI_USAGE.md).

Billed minutes follow GitHub's documented rule: each job that a runner picked
up counts its duration rounded up to the whole minute. A job cancelled before
a runner was assigned, a skipped job and a run that created no job count
nothing, but each is reported, because they show triggers that did no work.
Prices come from a dated table (tools/ci_prices.json, or --prices), so the
report states list prices and their source instead of fixed numbers in code.
Standard GitHub-hosted runners are free in public repositories; there the
list cost shows what the same usage would cost in a private one.

Each job is also placed in a runner class (docs/repo_governance/RUNNERS.md):
A for ubuntu-slim, D for the other GitHub-hosted images, B for a self-hosted
Linux runner and C for a self-hosted runner with Excel; anything else is
"unknown" and never priced. Per class the report gives the time jobs waited
for a runner (created to started) next to their execution time, and for B the
list cost a GitHub-hosted runner would have charged for the same work. C has
no GitHub-hosted equivalent, because no hosted runner has Excel, so no cost
is shown as avoided for it.
"""

from __future__ import annotations

import argparse
import csv
import datetime as dt
import json
import math
import os
import re
import statistics
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter
from collections.abc import Callable, Iterable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

API_VERSION = "2022-11-28"
SCHEMA_VERSION = 1
# The runs endpoint returns at most 1,000 results for one query.
SEARCH_CAP = 1000
PER_PAGE = 100
DEFAULT_PRICES = Path(__file__).resolve().with_name("ci_prices.json")
RUN_FIELDS = ("id", "name", "path", "event", "status", "conclusion", "created_at",
              "run_attempt", "head_branch")
JOB_FIELDS = ("id", "name", "status", "conclusion", "created_at", "started_at", "completed_at",
              "labels", "runner_name", "run_attempt")
ARTIFACT_FIELDS = ("id", "name", "size_in_bytes", "created_at", "expires_at", "expired")
SKUS = ("linux", "linux_slim", "linux_arm", "windows", "macos", "self_hosted", "unknown")
# The runner classes of docs/repo_governance/RUNNERS.md, and "unknown".
CLASSES = ("A", "B", "C", "D", "unknown")
SELF_HOSTED_CLASSES = ("B", "C")
# The events of a run that a pull request starts; their distinct head branches
# count the pull requests of a window, the activity a comparison divides by.
PULL_REQUEST_EVENTS = frozenset({"pull_request", "pull_request_target"})
# Name parts that differ between artifacts of one family: run IDs, attempts and SHAs.
VARIABLE_PART = re.compile(r"^(?:\d+|[0-9a-f]{7,40})$")

Get = Callable[[str], Any]


# ---------------------------------------------------------------------------
# Reading the API.

def api_root() -> str:
    return os.environ.get("GITHUB_API_URL", "https://api.github.com").rstrip("/")


def http_get(token: str, attempts: int = 3,
             sleep: Callable[[float], None] = time.sleep) -> Get:
    """A GET function for API paths; retries a server error or a dropped connection."""
    root = api_root()

    def get(path: str) -> Any:
        request = urllib.request.Request(f"{root}/{path}", headers={
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {token}",
            "X-GitHub-Api-Version": API_VERSION,
        })
        for attempt in range(1, attempts + 1):
            try:
                with urllib.request.urlopen(request, timeout=60) as response:
                    return json.load(response)
            except urllib.error.HTTPError as error:
                if error.code < 500 or attempt == attempts:
                    raise RuntimeError(f"GET {path}: HTTP {error.code}") from error
            except urllib.error.URLError as error:
                if attempt == attempts:
                    raise RuntimeError(f"GET {path}: {error.reason}") from error
            sleep(2 ** attempt)
        raise AssertionError("unreachable")

    return get


def paged(get: Get, path: str, key: str) -> list[dict[str, Any]]:
    """Every item of a paginated list endpoint; fails if fewer than total_count arrive."""
    items: list[dict[str, Any]] = []
    seen: set[Any] = set()
    total = None
    page = 1
    while total is None or len(seen) < total:
        separator = "&" if "?" in path else "?"
        body = get(f"{path}{separator}per_page={PER_PAGE}&page={page}")
        total = int(body["total_count"])
        batch = body[key]
        fresh = [item for item in batch if item["id"] not in seen]
        if not fresh:
            # An empty page, or one that repeats earlier items: the list moved or ended.
            break
        seen.update(item["id"] for item in fresh)
        items += fresh
        page += 1
    if total is not None and len(seen) < total:
        raise RuntimeError(f"{path}: read {len(seen)} of {total} items; the list is incomplete")
    return items


def stamp(moment: dt.datetime) -> str:
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def runs_between(get: Get, repository: str, start: dt.datetime,
                 end: dt.datetime) -> list[dict[str, Any]]:
    """Runs created in [start, end); a window over the API's cap is split in two."""
    created = urllib.parse.quote(f"{stamp(start)}..{stamp(end - dt.timedelta(seconds=1))}")
    path = f"repos/{repository}/actions/runs?created={created}"
    first = get(f"{path}&per_page=1&page=1")
    if int(first["total_count"]) > SEARCH_CAP:
        if end - start <= dt.timedelta(seconds=2):
            raise RuntimeError(f"more than {SEARCH_CAP} runs within {stamp(start)}")
        middle = start + (end - start) / 2
        middle = middle.replace(microsecond=0)
        return (runs_between(get, repository, start, middle)
                + runs_between(get, repository, middle, end))
    return paged(get, path, "workflow_runs")


def keep(item: Mapping[str, Any], fields: Sequence[str]) -> dict[str, Any]:
    return {name: item.get(name) for name in fields}


def collect(get: Get, repository: str, since: dt.date, until: dt.date,
            workers: int = 4) -> dict[str, Any]:
    """Read the runs created from since to until (inclusive, UTC) with their jobs."""
    start = dt.datetime.combine(since, dt.time(), tzinfo=dt.UTC)
    end = dt.datetime.combine(until + dt.timedelta(days=1), dt.time(), tzinfo=dt.UTC)
    runs: list[dict[str, Any]] = []
    week = dt.timedelta(days=7)
    cursor = start
    while cursor < end:
        runs += runs_between(get, repository, cursor, min(cursor + week, end))
        cursor += week
    unique = {run["id"]: run for run in runs}

    def jobs(run_id: int) -> list[dict[str, Any]]:
        return paged(get, f"repos/{repository}/actions/runs/{run_id}/jobs?filter=all", "jobs")

    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        all_jobs = list(pool.map(jobs, list(unique)))
    workflows = paged(get, f"repos/{repository}/actions/workflows", "workflows")
    artifacts = paged(get, f"repos/{repository}/actions/artifacts", "artifacts")
    meta = get(f"repos/{repository}")
    return {
        "schema_version": SCHEMA_VERSION,
        "repository": repository,
        "private": bool(meta.get("private")),
        "since": since.isoformat(),
        "until": until.isoformat(),
        "workflows": {item["path"]: item["name"] for item in workflows},
        "runs": [dict(keep(run, RUN_FIELDS), jobs=[keep(job, JOB_FIELDS) for job in job_list])
                 for run, job_list in zip(unique.values(), all_jobs, strict=True)],
        "artifacts": [keep(item, ARTIFACT_FIELDS) for item in artifacts],
    }


# ---------------------------------------------------------------------------
# Measuring.

def parse_time(text: str) -> dt.datetime:
    return dt.datetime.fromisoformat(text.replace("Z", "+00:00"))


def billed_minutes(seconds: float) -> int:
    """GitHub rounds the time of each job up to the whole minute."""
    return math.ceil(seconds / 60) if seconds > 0 else 0


def sku(labels: Iterable[str]) -> str:
    """The price class of a GitHub-hosted runner label; larger runners are unknown."""
    names = [label.lower() for label in labels]
    if "self-hosted" in names:
        return "self_hosted"
    for name in names:
        if name == "ubuntu-slim":
            return "linux_slim"
        if re.fullmatch(r"ubuntu-(?:latest|\d{2}\.\d{2})-arm", name):
            return "linux_arm"
        if re.fullmatch(r"ubuntu-(?:latest|\d{2}\.\d{2})", name):
            return "linux"
        if re.fullmatch(r"windows-(?:latest|\d{4})", name):
            return "windows"
        if re.fullmatch(r"macos-(?:latest|\d{2})", name):
            return "macos"
    return "unknown"


def runner_class(labels: Iterable[str]) -> str:
    """The runner class of a job from its labels, matched regardless of case:
    A ubuntu-slim; D another GitHub-hosted image; B a self-hosted Linux runner;
    C a self-hosted runner with Excel; "unknown" for anything else."""
    names = {label.lower() for label in labels}
    if "self-hosted" in names:
        if "excel" in names:
            return "C"
        if "linux" in names:
            return "B"
        return "unknown"
    price = sku(names)
    if price == "linux_slim":
        return "A"
    if price in ("linux", "linux_arm", "windows", "macos"):
        return "D"
    return "unknown"


def queue_seconds(job: Mapping[str, Any]) -> float | None:
    """How long a job a runner picked up waited for it, or None without both times."""
    if job_state(job) != "ran" or not job.get("created_at"):
        return None
    seconds = (parse_time(job["started_at"]) - parse_time(job["created_at"])).total_seconds()
    return max(0.0, seconds)


def job_state(job: Mapping[str, Any]) -> str:
    """"unfinished" (still queued or running, or with no recorded times), "skipped",
    "no_runner" (finished before a runner was assigned) or "ran"."""
    if job.get("status") != "completed":
        return "unfinished"
    if job.get("conclusion") == "skipped":
        return "skipped"
    if not job.get("runner_name"):
        return "no_runner"
    if not (job.get("started_at") and job.get("completed_at")):
        return "unfinished"
    return "ran"


def job_seconds(job: Mapping[str, Any]) -> float | None:
    """The running time of a finished job a runner picked up, or None otherwise."""
    if job_state(job) != "ran":
        return None
    seconds = (parse_time(job["completed_at"]) - parse_time(job["started_at"])).total_seconds()
    return max(0.0, seconds)


def percentile(values: Sequence[float], share: float) -> float:
    """Nearest-rank percentile; 0 for no values."""
    if not values:
        return 0.0
    ordered = sorted(values)
    return ordered[max(0, math.ceil(share * len(ordered)) - 1)]


@dataclass
class Tally:
    runs: int = 0
    jobs: int = 0
    exact_seconds: float = 0.0
    billed_minutes: int = 0
    cancelled_billed_minutes: int = 0
    failed_billed_minutes: int = 0
    jobs_without_runner: int = 0
    skipped_jobs: int = 0
    unfinished_jobs: int = 0
    runs_without_jobs: int = 0
    unfinished_runs: int = 0
    events: Counter[str] = field(default_factory=Counter)
    conclusions: Counter[str] = field(default_factory=Counter)
    sku_minutes: Counter[str] = field(default_factory=Counter)
    class_minutes: Counter[str] = field(default_factory=Counter)
    run_seconds: list[float] = field(default_factory=list)
    queue_seconds: list[float] = field(default_factory=list)
    queue_unknown: int = 0

    def add_job(self, job: Mapping[str, Any]) -> float:
        state = job_state(job)
        if state == "skipped":
            self.skipped_jobs += 1
        elif state == "no_runner":
            self.jobs_without_runner += 1
        elif state == "unfinished":
            self.unfinished_jobs += 1
        seconds = job_seconds(job)
        if seconds is None:
            return 0.0
        minutes = billed_minutes(seconds)
        self.jobs += 1
        self.exact_seconds += seconds
        self.billed_minutes += minutes
        self.sku_minutes[sku(job.get("labels") or [])] += minutes
        self.class_minutes[runner_class(job.get("labels") or [])] += minutes
        if job.get("conclusion") == "cancelled":
            self.cancelled_billed_minutes += minutes
        elif job.get("conclusion") == "failure":
            self.failed_billed_minutes += minutes
        waited = queue_seconds(job)
        if waited is None:
            self.queue_unknown += 1
        else:
            self.queue_seconds.append(waited)
        return seconds

    def add_run(self, run: Mapping[str, Any]) -> None:
        self.runs += 1
        self.events[str(run.get("event"))] += 1
        self.conclusions[str(run.get("conclusion"))] += 1
        jobs = run.get("jobs") or []
        if not jobs:
            self.runs_without_jobs += 1
        seconds = sum(self.add_job(job) for job in jobs)
        # A run that has not finished, or still has an unfinished job, is left out
        # of the duration statistics: its time is not known yet.
        if run.get("status") != "completed" or any(
                job_state(job) == "unfinished" for job in jobs):
            self.unfinished_runs += 1
        elif any(job_seconds(job) is not None for job in jobs):
            self.run_seconds.append(seconds)


def workflow_key(run: Mapping[str, Any]) -> str:
    return str(run.get("path") or run.get("name") or "unknown").split("@", 1)[0]


def cost(minutes: Mapping[str, int], prices: Mapping[str, Any]) -> float:
    rates = prices["per_minute"]
    return round(sum(count * float(rates.get(name, 0.0)) for name, count in minutes.items()), 2)


def tally_row(name: str, tally: Tally, total: int, prices: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "workflow": name,
        "runs": tally.runs,
        "jobs": tally.jobs,
        "billed_minutes": tally.billed_minutes,
        "exact_minutes": round(tally.exact_seconds / 60, 1),
        "share": round(tally.billed_minutes / total, 4) if total else 0.0,
        "rounding_overhead": (round(1 - tally.exact_seconds / 60 / tally.billed_minutes, 4)
                              if tally.billed_minutes else 0.0),
        "median_run_seconds": round(statistics.median(tally.run_seconds), 1)
        if tally.run_seconds else 0.0,
        "p95_run_seconds": round(percentile(tally.run_seconds, 0.95), 1),
        "cancelled_billed_minutes": tally.cancelled_billed_minutes,
        "failed_billed_minutes": tally.failed_billed_minutes,
        **queue_figures(tally),
        "jobs_without_runner": tally.jobs_without_runner,
        "skipped_jobs": tally.skipped_jobs,
        "unfinished_jobs": tally.unfinished_jobs,
        "runs_without_jobs": tally.runs_without_jobs,
        "unfinished_runs": tally.unfinished_runs,
        "events": dict(sorted(tally.events.items())),
        "conclusions": dict(sorted(tally.conclusions.items())),
        "sku_minutes": dict(sorted(tally.sku_minutes.items())),
        "class_minutes": dict(sorted(tally.class_minutes.items())),
        "list_cost": cost(tally.sku_minutes, prices),
    }


def queue_figures(tally: Tally) -> dict[str, Any]:
    """The P50, P95 and longest wait for a runner, in seconds, and how many jobs
    lacked the time they were created (an export written before it was read)."""
    waits = tally.queue_seconds
    return {
        "queue_p50_seconds": round(percentile(waits, 0.5), 1),
        "queue_p95_seconds": round(percentile(waits, 0.95), 1),
        "queue_max_seconds": round(max(waits), 1) if waits else 0.0,
        "queue_unknown_jobs": tally.queue_unknown,
    }


def class_rows(runs: Sequence[Mapping[str, Any]], prices: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Usage per runner class: jobs, execution and queue time, GitHub minutes and
    list cost, failed and cancelled minutes, and for a self-hosted class the list
    cost of its hosted equivalent where one exists."""
    tallies = {name: Tally() for name in CLASSES}
    for item in runs:
        for job in item.get("jobs") or []:
            tallies[runner_class(job.get("labels") or [])].add_job(job)
    equivalents = prices.get("hosted_equivalent") or {}
    rates = prices["per_minute"]
    rows = []
    for name, tally in tallies.items():
        hosted = name not in SELF_HOSTED_CLASSES and name != "unknown"
        equivalent = equivalents.get(name)
        rows.append({
            "class": name,
            "jobs": tally.jobs,
            "execution_minutes": tally.billed_minutes,
            "exact_minutes": round(tally.exact_seconds / 60, 1),
            **queue_figures(tally),
            "github_minutes": tally.billed_minutes if hosted else 0,
            "list_cost": cost(tally.sku_minutes, prices) if hosted else 0.0,
            "failed_minutes": tally.failed_billed_minutes,
            "cancelled_minutes": tally.cancelled_billed_minutes,
            "hosted_equivalent": equivalent,
            "avoided_cost": (round(tally.billed_minutes * float(rates[equivalent]), 2)
                             if name in SELF_HOSTED_CLASSES and equivalent else None),
        })
    return rows


def artifact_family(name: str) -> str:
    parts = [part for part in name.split("-") if not VARIABLE_PART.match(part)]
    return "-".join(parts) or name


def artifact_rows(artifacts: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Artifact storage per name family as listed now, with its retention in days."""
    families: dict[str, dict[str, Any]] = {}
    for item in artifacts:
        name = artifact_family(str(item["name"]))
        family = families.setdefault(name, {"family": name, "artifacts": 0, "live_bytes": 0,
                                            "expired": 0, "retention_days": set()})
        family["artifacts"] += 1
        created, expires = parse_time(item["created_at"]), parse_time(item["expires_at"])
        family["retention_days"].add(round((expires - created).total_seconds() / 86400))
        if item.get("expired"):
            family["expired"] += 1
        else:
            family["live_bytes"] += int(item["size_in_bytes"])
    rows = sorted(families.values(), key=lambda row: (-row["live_bytes"], row["family"]))
    for row in rows:
        row["retention_days"] = sorted(row["retention_days"])
    return rows


def pull_requests(runs: Sequence[Mapping[str, Any]]) -> int:
    """The pull requests that started a run: distinct head branches of their events."""
    return len({run.get("head_branch") for run in runs
                if run.get("event") in PULL_REQUEST_EVENTS and run.get("head_branch")})


def report(data: Mapping[str, Any], prices: Mapping[str, Any]) -> dict[str, Any]:
    if data.get("schema_version") != SCHEMA_VERSION:
        raise ValueError(f"unsupported export schema {data.get('schema_version')!r}")
    tallies: dict[str, Tally] = {}
    for run in data["runs"]:
        tallies.setdefault(workflow_key(run), Tally()).add_run(run)
    total = sum(tally.billed_minutes for tally in tallies.values())
    names = data.get("workflows") or {}
    rows = [dict(tally_row(key, tally, total, prices), name=names.get(key, key))
            for key, tally in tallies.items()]
    rows.sort(key=lambda row: (-row["billed_minutes"], row["workflow"]))
    since, until = dt.date.fromisoformat(data["since"]), dt.date.fromisoformat(data["until"])
    if until < since:
        raise ValueError(f"the export ends ({until}) before it starts ({since})")
    overall = Tally()
    for run in data["runs"]:
        overall.add_run(run)
    return {
        "schema_version": SCHEMA_VERSION,
        "repository": data["repository"],
        "private": data["private"],
        "since": data["since"],
        "until": data["until"],
        "days": (until - since).days + 1,
        "activity": {"pull_requests": pull_requests(data["runs"])},
        "prices": {name: prices[name] for name in ("source", "retrieved", "currency")},
        "totals": tally_row("total", overall, total, prices),
        "classes": class_rows(data["runs"], prices),
        "workflows": rows,
        "artifacts": artifact_rows(data.get("artifacts") or []),
    }


def activity(result: Mapping[str, Any]) -> int | None:
    """The pull requests of a report, or None for a report made before they were counted."""
    count = (result.get("activity") or {}).get("pull_requests")
    return count if isinstance(count, int) else None


def per(value: float, count: int | None, digits: int = 3) -> float | None:
    return round(value / count, digits) if count else None


def change(before: float | None, after: float | None) -> float | None:
    """The relative change from before to after, or None when before is zero or unknown."""
    if before is None or after is None or not before:
        return None
    return round(after / before - 1, 4)


def compare_row(key: str, a: Mapping[str, Any], b: Mapping[str, Any],
                before: Mapping[str, Any], after: Mapping[str, Any]) -> dict[str, Any]:
    prs_before, prs_after = activity(before), activity(after)
    billed_before, billed_after = a.get("billed_minutes", 0), b.get("billed_minutes", 0)
    cost_before, cost_after = a.get("list_cost", 0.0), b.get("list_cost", 0.0)
    row = {
        "workflow": key,
        "billed_before": billed_before,
        "billed_after": billed_after,
        "per_day_before": round(billed_before / before["days"], 2),
        "per_day_after": round(billed_after / after["days"], 2),
        "per_pr_before": per(billed_before, prs_before),
        "per_pr_after": per(billed_after, prs_after),
        "cost_before": cost_before,
        "cost_after": cost_after,
        "cost_per_day_before": round(cost_before / before["days"], 6),
        "cost_per_day_after": round(cost_after / after["days"], 6),
        "cost_per_pr_before": per(cost_before, prs_before, 6),
        "cost_per_pr_after": per(cost_after, prs_after, 6),
        "runs_before": a.get("runs", 0),
        "runs_after": b.get("runs", 0),
        "cancelled_before": a.get("cancelled_billed_minutes", 0),
        "cancelled_after": b.get("cancelled_billed_minutes", 0),
    }
    row["cost_per_day_change"] = change(row["cost_per_day_before"], row["cost_per_day_after"])
    row["cost_per_pr_change"] = change(row["cost_per_pr_before"], row["cost_per_pr_after"])
    row["cancelled_per_day_change"] = change(row["cancelled_before"] / before["days"],
                                             row["cancelled_after"] / after["days"])
    return row


def window(result: Mapping[str, Any]) -> dict[str, Any]:
    """The window and activity of a report, as the comparison names them."""
    return {"since": result["since"], "until": result["until"], "days": result["days"],
            "pull_requests": activity(result)}


def compare(before: Mapping[str, Any], after: Mapping[str, Any]) -> list[dict[str, Any]]:
    """The change between two reports: the total first, then each workflow.

    Each figure is given as it is, per day, and per pull request of its window
    (activity()), so that windows of different length and activity can be
    compared. A report made before pull requests were counted has no figure
    per pull request; make it again from its export with --input.
    """
    old = {row["workflow"]: row for row in before["workflows"]}
    new = {row["workflow"]: row for row in after["workflows"]}
    rows = [compare_row(key, old.get(key, {}), new.get(key, {}), before, after)
            for key in sorted(set(old) | set(new))]
    rows.sort(key=lambda row: (-row["per_day_before"], row["workflow"]))
    return [compare_row("total", before["totals"], after["totals"], before, after), *rows]


# ---------------------------------------------------------------------------
# Writing.

CSV_FIELDS = ("workflow", "name", "runs", "jobs", "billed_minutes", "exact_minutes", "share",
              "rounding_overhead", "median_run_seconds", "p95_run_seconds",
              "queue_p50_seconds", "queue_p95_seconds", "queue_max_seconds",
              "queue_unknown_jobs", "cancelled_billed_minutes", "failed_billed_minutes",
              "jobs_without_runner", "skipped_jobs", "unfinished_jobs", "runs_without_jobs",
              "unfinished_runs", "list_cost")
CLASS_FIELDS = ("class", "jobs", "execution_minutes", "exact_minutes", "queue_p50_seconds",
                "queue_p95_seconds", "queue_max_seconds", "queue_unknown_jobs",
                "github_minutes", "list_cost", "failed_minutes", "cancelled_minutes",
                "hosted_equivalent", "avoided_cost")


def percent(value: float) -> str:
    return f"{100 * value:.1f}%"


def markdown(result: Mapping[str, Any], comparison: Sequence[Mapping[str, Any]] | None) -> str:
    totals, prices = result["totals"], result["prices"]
    visibility = "private" if result["private"] else "public"
    lines = [
        f"# Actions usage of {result['repository']}", "",
        f"Runs created from {result['since']} to {result['until']} (UTC, {result['days']} days); "
        f"{visibility} repository.", "",
        f"- Runs: {totals['runs']}; jobs a runner picked up: {totals['jobs']}",
        f"- Billed minutes: {totals['billed_minutes']} (exact {totals['exact_minutes']}; "
        f"rounding {percent(totals['rounding_overhead'])})",
        f"- Billed minutes of cancelled jobs: {totals['cancelled_billed_minutes']}",
        f"- Jobs cancelled before a runner was assigned: {totals['jobs_without_runner']}; "
        f"skipped jobs: {totals['skipped_jobs']}; runs with no job: {totals['runs_without_jobs']}",
        f"- List cost: {totals['list_cost']:.2f} {prices['currency']} "
        f"(prices from {prices['source']}, retrieved {prices['retrieved']})",
    ]
    if totals["unfinished_runs"]:
        lines.append(f"- **Provisional**: {totals['unfinished_runs']} runs had not finished "
                     f"when they were read ({totals['unfinished_jobs']} unfinished jobs). Their "
                     "finished jobs are counted, their unfinished jobs are not, and they are "
                     "left out of the median and P95; read the window again once they end.")
    unknown = totals["sku_minutes"].get("unknown", 0)
    if unknown:
        lines.append(f"- {unknown} billed minutes ran on runners with no known price class "
                     "(larger or custom runners); the list cost leaves them out.")
    if not result["private"]:
        lines.append("- Standard GitHub-hosted runners are free in public repositories: the list "
                     "cost is what the same usage would cost in a private repository.")
    lines += class_lines(result)
    lines += ["", "| Workflow | Runs | Billed min | Share | Rounding | Median s | P95 s "
              "| Cancelled min | No runner | Skipped jobs | List cost |",
              "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |"]
    for row in result["workflows"]:
        lines.append(
            f"| `{row['workflow']}` | {row['runs']} | {row['billed_minutes']} "
            f"| {percent(row['share'])} | {percent(row['rounding_overhead'])} "
            f"| {row['median_run_seconds']:.0f} | {row['p95_run_seconds']:.0f} "
            f"| {row['cancelled_billed_minutes']} | {row['jobs_without_runner']} "
            f"| {row['skipped_jobs']} | {row['list_cost']:.2f} |")
    lines += ["", "Artifacts as listed when the report was read, by name family:", "",
              "| Artifact family | Artifacts | Live bytes | Expired | Retention days |",
              "| --- | ---: | ---: | ---: | --- |"]
    for item in result["artifacts"]:
        days = ", ".join(str(day) for day in item["retention_days"])
        lines.append(f"| `{item['family']}` | {item['artifacts']} | {item['live_bytes']} "
                     f"| {item['expired']} | {days} |")
    if comparison is not None:
        lines += change_lines(result, comparison)
    return "\n".join(lines) + "\n"


def counted(pull_requests: int | None) -> str:
    if pull_requests is None:
        return "pull requests not counted"
    return f"{pull_requests} pull request{'' if pull_requests == 1 else 's'}"


def shown(value: float | None, digits: int = 2) -> str:
    return "—" if value is None else f"{value:.{digits}f}"


def shown_change(value: float | None) -> str:
    return "—" if value is None else f"{100 * value:+.1f}%"


def change_lines(result: Mapping[str, Any],
                 comparison: Sequence[Mapping[str, Any]]) -> list[str]:
    before = result.get("compared_with") or {}
    prs_before, prs_after = before.get("pull_requests"), activity(result)
    lines = ["", "## Change", ""]
    if before:
        lines += [f"Before: {before['since']} to {before['until']} ({before['days']} days, "
                  f"{counted(prs_before)}). After: {result['since']} to {result['until']} "
                  f"({result['days']} days, {counted(prs_after)}).", ""]
    lines += ["Normalised for activity: each figure per day and per pull request, a pull "
              "request being a distinct head branch of the `pull_request` and "
              "`pull_request_target` runs of its window. Per pull request suits the workflows "
              "that pull requests start; scheduled and issue workflows compare per day. A "
              "report made before pull requests were counted shows — per pull request: make "
              "it again from its export with `--input`.", "",
              "| Workflow | Billed before | Billed after | Per day before | Per day after "
              "| Per PR before | Per PR after | Cost per day before | Cost per day after "
              "| Cost per day change | Cost per PR change | Runs before | Runs after "
              "| Cancelled before | Cancelled after | Cancelled per day change |",
              "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: "
              "| ---: | ---: | ---: | ---: | ---: |"]
    for row in comparison:
        name = "**Total**" if row["workflow"] == "total" else f"`{row['workflow']}`"
        lines.append(
            f"| {name} | {row['billed_before']} | {row['billed_after']} "
            f"| {row['per_day_before']} | {row['per_day_after']} "
            f"| {shown(row['per_pr_before'])} | {shown(row['per_pr_after'])} "
            f"| {row['cost_per_day_before']:.4f} | {row['cost_per_day_after']:.4f} "
            f"| {shown_change(row['cost_per_day_change'])} "
            f"| {shown_change(row['cost_per_pr_change'])} | {row['runs_before']} "
            f"| {row['runs_after']} | {row['cancelled_before']} | {row['cancelled_after']} "
            f"| {shown_change(row['cancelled_per_day_change'])} |")
    return lines


def class_lines(result: Mapping[str, Any]) -> list[str]:
    currency = result["prices"]["currency"]
    lines = ["", "Runner classes (docs/repo_governance/RUNNERS.md): queue is the time a job "
             "waited for a runner; GitHub minutes and list cost count GitHub-hosted classes "
             "only; avoided cost is the list cost of the hosted equivalent of a self-hosted "
             "class, where one exists.", "",
             "| Class | Jobs | Execution min | Queue P50 s | Queue P95 s | Queue max s "
             "| GitHub min | List cost | Failed min | Cancelled min | Avoided cost |",
             "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |"]
    for row in result.get("classes") or []:
        if not row["jobs"]:
            continue
        if row["avoided_cost"] is not None:
            avoided = f"{row['avoided_cost']:.2f} ({row['hosted_equivalent']})"
        elif row["class"] in SELF_HOSTED_CLASSES:
            avoided = "none: no hosted equivalent"
        else:
            avoided = "—"
        lines.append(
            f"| {row['class']} | {row['jobs']} | {row['execution_minutes']} "
            f"| {row['queue_p50_seconds']:.0f} | {row['queue_p95_seconds']:.0f} "
            f"| {row['queue_max_seconds']:.0f} | {row['github_minutes']} "
            f"| {row['list_cost']:.2f} | {row['failed_minutes']} | {row['cancelled_minutes']} "
            f"| {avoided} |")
    unknown_queue = sum(row["queue_unknown_jobs"] for row in result.get("classes") or [])
    if unknown_queue:
        lines += ["", f"{unknown_queue} jobs have no recorded creation time (an export written "
                  "before it was read), so their wait is left out of the queue figures."]
    unknown = next((row for row in result.get("classes") or [] if row["class"] == "unknown"), None)
    if unknown and unknown["jobs"]:
        lines += ["", f"{unknown['jobs']} jobs ran on runners whose labels match no class; "
                  f"their {unknown['execution_minutes']} minutes are not priced ({currency})."]
    return lines


def write_outputs(result: dict[str, Any], comparison: list[dict[str, Any]] | None,
                  out: Path) -> str:
    out.mkdir(parents=True, exist_ok=True)
    if comparison is not None:
        result = dict(result, comparison=comparison)
    (out / "report.json").write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    with (out / "workflows.csv").open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, CSV_FIELDS, extrasaction="ignore", lineterminator="\n")
        writer.writeheader()
        writer.writerows(result["workflows"])
    with (out / "classes.csv").open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, CLASS_FIELDS, extrasaction="ignore", lineterminator="\n")
        writer.writeheader()
        writer.writerows(result.get("classes") or [])
    text = markdown(result, comparison)
    (out / "summary.md").write_text(text, encoding="utf-8")
    return text


def load_prices(path: Path) -> dict[str, Any]:
    prices = json.loads(path.read_text(encoding="utf-8"))
    for name in ("source", "retrieved", "currency", "per_minute"):
        if name not in prices:
            raise ValueError(f"{path}: the price table has no {name!r}")
    dt.date.fromisoformat(prices["retrieved"])
    for name, value in prices["per_minute"].items():
        if name not in SKUS or not isinstance(value, (int, float)) or value < 0:
            raise ValueError(f"{path}: invalid per-minute price {name!r}: {value!r}")
    for name, value in (prices.get("hosted_equivalent") or {}).items():
        if name not in SELF_HOSTED_CLASSES:
            raise ValueError(f"{path}: hosted_equivalent names {name!r}, not a self-hosted class")
        if name == "C" and value is not None:
            raise ValueError(f"{path}: class C has no GitHub-hosted equivalent; set it to null")
        if value is not None and (value not in prices["per_minute"] or value == "self_hosted"):
            raise ValueError(f"{path}: hosted_equivalent of {name} is {value!r}, "
                             "not a priced GitHub-hosted class")
    return dict(prices)


def parse_args(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--repository", help="owner/name; reads GITHUB_TOKEN")
    source.add_argument("--input", type=Path, help="an export written with --export")
    parser.add_argument("--since", type=dt.date.fromisoformat,
                        help="first day of runs to read, YYYY-MM-DD (UTC)")
    parser.add_argument("--until", type=dt.date.fromisoformat,
                        help="last day of runs to read, YYYY-MM-DD (UTC); default today")
    parser.add_argument("--export", type=Path, help="also write the data read to this file")
    parser.add_argument("--prices", type=Path, default=DEFAULT_PRICES)
    parser.add_argument("--compare", type=Path, help="an earlier report.json to compare with")
    parser.add_argument("--output-dir", type=Path, default=Path("test-results/ci-usage"))
    parser.add_argument("--summary", type=Path, help="append the Markdown report to this file")
    parser.add_argument("--workers", type=int, default=4, help="parallel job reads (default 4)")
    args = parser.parse_args(argv)
    if args.repository:
        if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", args.repository):
            parser.error("repository must have the form owner/name")
        if not args.since:
            parser.error("--repository requires --since")
        args.until = args.until or dt.datetime.now(dt.UTC).date()
        if args.until < args.since:
            parser.error("--until is before --since")
    return args


def load_data(args: argparse.Namespace) -> dict[str, Any]:
    if args.input:
        data: dict[str, Any] = json.loads(args.input.read_text(encoding="utf-8"))
        return data
    token = os.environ.get("GITHUB_TOKEN", "")
    if not token:
        raise RuntimeError("--repository requires GITHUB_TOKEN")
    data = collect(http_get(token), args.repository, args.since, args.until, args.workers)
    if args.export:
        args.export.parent.mkdir(parents=True, exist_ok=True)
        args.export.write_text(json.dumps(data) + "\n", encoding="utf-8")
    return data


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        prices = load_prices(args.prices)
        result = report(load_data(args), prices)
        comparison = None
        if args.compare:
            earlier = json.loads(args.compare.read_text(encoding="utf-8"))
            comparison = compare(earlier, result)
            result["compared_with"] = window(earlier)
        text = write_outputs(result, comparison, args.output_dir)
    except (OSError, RuntimeError, ValueError, KeyError, TypeError) as error:
        print(f"ERROR: {error}", file=sys.stderr)
        return 2
    print(text, end="")
    if args.summary:
        with args.summary.open("a", encoding="utf-8") as handle:
            handle.write(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
