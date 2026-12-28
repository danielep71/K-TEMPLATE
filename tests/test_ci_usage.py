"""Tests for the Actions usage report (tools/ci_usage.py)."""

from __future__ import annotations

import contextlib
import csv
import datetime as dt
import io
import itertools
import json
import sys
import tempfile
import unittest
import unittest.mock
import urllib.error
import urllib.parse
from collections.abc import Mapping
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))

import ci_usage  # noqa: E402

REPOSITORY = "example-org/sample-project"
PRICES = ci_usage.load_prices(ci_usage.DEFAULT_PRICES)
IDS = itertools.count(1000)


def job(seconds: float | None, conclusion: str = "success", labels: tuple[str, ...] = (
        "ubuntu-24.04",), runner: str | None = "runner 1", name: str = "build") -> dict[str, Any]:
    start = dt.datetime(2026, 12, 1, 10, 0, tzinfo=dt.UTC)
    return {
        "id": next(IDS), "name": name, "status": "completed", "conclusion": conclusion,
        "started_at": ci_usage.stamp(start) if seconds is not None else None,
        "completed_at": (ci_usage.stamp(start + dt.timedelta(seconds=seconds))
                         if seconds is not None else None),
        "labels": list(labels), "runner_name": runner, "run_attempt": 1,
    }


def run(number: int, path: str, *jobs: dict[str, Any], event: str = "pull_request",
        conclusion: str = "success", created: str = "2026-12-01T10:00:00Z") -> dict[str, Any]:
    return {"id": number, "name": path, "path": path, "event": event, "status": "completed",
            "conclusion": conclusion, "created_at": created, "run_attempt": 1,
            "head_branch": "main", "jobs": list(jobs)}


def export(*runs: dict[str, Any], artifacts: tuple[dict[str, Any], ...] = (),
           private: bool = False) -> dict[str, Any]:
    return {"schema_version": 1, "repository": REPOSITORY, "private": private,
            "since": "2026-12-01", "until": "2026-12-10",
            "workflows": {".github/workflows/ci.yml": "CI"},
            "runs": list(runs), "artifacts": list(artifacts)}


class FakeApi:
    """Serves list endpoints from fixed item lists, with GitHub's paging and search cap."""

    def __init__(self, runs: list[dict[str, Any]], jobs: Mapping[int, list[dict[str, Any]]],
                 cap: int = ci_usage.SEARCH_CAP, short_page: int | None = None) -> None:
        self.runs, self.jobs, self.cap, self.short_page = runs, jobs, cap, short_page
        self.paths: list[str] = []

    def page(self, items: list[dict[str, Any]], query: Mapping[str, list[str]],
             key: str, total: int | None = None) -> dict[str, Any]:
        size, number = int(query["per_page"][0]), int(query["page"][0])
        chunk = items[(number - 1) * size:number * size]
        if self.short_page == number:
            chunk = []
        return {"total_count": len(items) if total is None else total, key: chunk}

    def __call__(self, path: str) -> Any:
        self.paths.append(path)
        url = urllib.parse.urlsplit(path)
        query = urllib.parse.parse_qs(url.query)
        if url.path.endswith("/actions/runs"):
            low, high = (ci_usage.parse_time(part) for part in query["created"][0].split(".."))
            found = [r for r in self.runs if low <= ci_usage.parse_time(r["created_at"]) <= high]
            if len(found) > self.cap:
                return {"total_count": len(found), "workflow_runs": found[:1]}
            return self.page(found, query, "workflow_runs")
        if url.path.endswith("/jobs"):
            return self.page(self.jobs[int(url.path.split("/")[-2])], query, "jobs")
        if url.path.endswith("/actions/workflows"):
            return self.page([{"id": 1, "path": ".github/workflows/ci.yml", "name": "CI"}],
                             query, "workflows")
        if url.path.endswith("/actions/artifacts"):
            return self.page([], query, "artifacts")
        if url.path == f"repos/{REPOSITORY}":
            return {"private": True}
        raise AssertionError(f"unexpected request {path}")


def api_runs(count: int, start: str = "2026-12-01T00:00:00Z") -> list[dict[str, Any]]:
    first = ci_usage.parse_time(start)
    return [{"id": n, "name": "CI", "path": ".github/workflows/ci.yml", "event": "push",
             "status": "completed", "conclusion": "success",
             "created_at": ci_usage.stamp(first + dt.timedelta(minutes=n)), "run_attempt": 1,
             "head_branch": "main"} for n in range(1, count + 1)]


class BillingTests(unittest.TestCase):
    def test_each_job_is_rounded_up_to_the_whole_minute(self) -> None:
        self.assertEqual([ci_usage.billed_minutes(s) for s in (0, 1, 59, 60, 61, 125)],
                         [0, 1, 1, 1, 2, 3])

    def test_runner_labels_map_to_price_classes(self) -> None:
        cases = {("ubuntu-24.04",): "linux", ("ubuntu-latest",): "linux",
                 ("ubuntu-slim",): "linux_slim", ("ubuntu-24.04-arm",): "linux_arm",
                 ("windows-2025",): "windows", ("macos-15",): "macos",
                 ("self-hosted", "linux"): "self_hosted", ("ubuntu-24.04-16core",): "unknown",
                 (): "unknown"}
        for labels, expected in cases.items():
            with self.subTest(labels=labels):
                self.assertEqual(ci_usage.sku(labels), expected)

    def test_a_job_without_a_runner_or_skipped_is_not_billed(self) -> None:
        tally = ci_usage.Tally()
        tally.add_run(run(1, "ci.yml", job(30, "cancelled", runner=None),
                          job(None, "skipped", runner=None), job(30, "cancelled"),
                          job(90)))
        self.assertEqual((tally.jobs, tally.billed_minutes, tally.cancelled_billed_minutes),
                         (2, 3, 1))
        self.assertEqual((tally.jobs_without_runner, tally.skipped_jobs), (1, 1))

    def test_unfinished_jobs_and_runs_are_counted_apart(self) -> None:
        running = dict(job(None), status="in_progress", conclusion=None)
        queued = dict(job(None, runner=None), status="queued", conclusion=None)
        tally = ci_usage.Tally()
        tally.add_run(dict(run(1, "ci.yml", job(30), running, queued), status="in_progress",
                           conclusion=None))
        tally.add_run(run(2, "ci.yml", job(90)))
        self.assertEqual((tally.jobs, tally.billed_minutes), (2, 3))
        self.assertEqual((tally.unfinished_jobs, tally.jobs_without_runner), (2, 0))
        self.assertEqual((tally.unfinished_runs, tally.run_seconds), (1, [90.0]))

    def test_a_report_with_unfinished_runs_is_marked_provisional(self) -> None:
        running = dict(job(None), status="in_progress", conclusion=None)
        data = export(dict(run(1, "ci.yml", running), status="in_progress", conclusion=None))
        text = ci_usage.markdown(ci_usage.report(data, PRICES), None)
        self.assertIn("**Provisional**: 1 runs had not finished", text)
        finished = ci_usage.markdown(ci_usage.report(export(run(2, "ci.yml", job(5))), PRICES),
                                     None)
        self.assertNotIn("Provisional", finished)

    def test_a_job_with_no_times_is_not_billed(self) -> None:
        tally = ci_usage.Tally()
        tally.add_run(run(1, "ci.yml", job(None)))
        self.assertEqual((tally.jobs, tally.billed_minutes, tally.unfinished_jobs),
                         (0, 0, 1))

    def test_percentile_uses_the_nearest_rank(self) -> None:
        values = [float(n) for n in range(1, 21)]
        self.assertEqual(ci_usage.percentile(values, 0.95), 19.0)
        self.assertEqual(ci_usage.percentile([7.0], 0.95), 7.0)
        self.assertEqual(ci_usage.percentile([], 0.95), 0.0)


class ReportTests(unittest.TestCase):
    def test_report_per_workflow(self) -> None:
        data = export(
            run(1, ".github/workflows/ci.yml@refs/heads/main", job(30), job(90)),
            run(2, ".github/workflows/ci.yml", job(150), event="push"),
            run(3, ".github/workflows/triage.yml", job(5, "cancelled"), conclusion="cancelled"),
            run(4, ".github/workflows/triage.yml", conclusion="cancelled"),
        )
        result = ci_usage.report(data, PRICES)
        rows = {row["workflow"]: row for row in result["workflows"]}
        ci = rows[".github/workflows/ci.yml"]
        self.assertEqual((ci["runs"], ci["jobs"], ci["billed_minutes"], ci["exact_minutes"]),
                         (2, 3, 6, 4.5))
        self.assertEqual(ci["name"], "CI")
        self.assertEqual(ci["events"], {"pull_request": 1, "push": 1})
        self.assertEqual((ci["median_run_seconds"], ci["p95_run_seconds"]), (135.0, 150.0))
        self.assertEqual(ci["list_cost"], round(6 * PRICES["per_minute"]["linux"], 2))
        triage = rows[".github/workflows/triage.yml"]
        self.assertEqual((triage["cancelled_billed_minutes"], triage["runs_without_jobs"]),
                         (1, 1))
        self.assertEqual(result["totals"]["billed_minutes"], 7)
        self.assertEqual(result["days"], 10)
        self.assertEqual([row["workflow"] for row in result["workflows"]],
                         [".github/workflows/ci.yml", ".github/workflows/triage.yml"])

    def test_artifacts_group_by_family_and_ignore_expired_bytes(self) -> None:
        def artifact(name: str, size: int, expired: bool = False) -> dict[str, Any]:
            return {"id": next(IDS), "name": name, "size_in_bytes": size,
                    "created_at": "2026-12-01T00:00:00Z",
                    "expires_at": "2026-12-31T00:00:00Z", "expired": expired}
        data = export(artifacts=(
            artifact("integrity-0123456789abcdef0123456789abcdef01234567-51-1", 100),
            artifact("integrity-fedcba9876543210fedcba9876543210fedcba98-52-1", 50),
            artifact("integrity-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa-53-1", 70, expired=True),
            artifact("codeql-pr-python-60-1", 10)))
        rows = ci_usage.report(data, PRICES)["artifacts"]
        self.assertEqual(rows[0], {"family": "integrity", "artifacts": 3, "live_bytes": 150,
                                   "expired": 1, "retention_days": [30]})
        self.assertEqual(rows[1]["family"], "codeql-pr-python")

    def test_unknown_runner_minutes_are_reported_and_not_priced(self) -> None:
        data = export(run(1, ".github/workflows/ci.yml", job(60, labels=("big-runner",))))
        result = ci_usage.report(data, PRICES)
        self.assertEqual(result["totals"]["list_cost"], 0.0)
        self.assertIn("no known price class", ci_usage.markdown(result, None))

    def test_public_report_says_runners_are_free(self) -> None:
        text = ci_usage.markdown(ci_usage.report(export(), PRICES), None)
        self.assertIn("free in public repositories", text)
        private = ci_usage.markdown(ci_usage.report(export(private=True), PRICES), None)
        self.assertNotIn("free in public repositories", private)

    def test_unsupported_schema_is_refused(self) -> None:
        with self.assertRaisesRegex(ValueError, "schema"):
            ci_usage.report(dict(export(), schema_version=99), PRICES)

    def test_reversed_window_is_refused(self) -> None:
        with self.assertRaisesRegex(ValueError, "before it starts"):
            ci_usage.report(dict(export(), since="2026-12-10", until="2026-12-01"), PRICES)

    def test_comparison_per_day(self) -> None:
        before = ci_usage.report(export(run(1, "a.yml", job(600)), run(2, "b.yml", job(60))),
                                 PRICES)
        after = ci_usage.report(dict(export(run(3, "a.yml", job(120))), until="2026-12-05"),
                                PRICES)
        rows = {row["workflow"]: row for row in ci_usage.compare(before, after)}
        self.assertEqual((rows["a.yml"]["per_day_before"], rows["a.yml"]["per_day_after"]),
                         (1.0, 0.4))
        self.assertEqual((rows["b.yml"]["billed_before"], rows["b.yml"]["billed_after"]), (1, 0))


class ReadTests(unittest.TestCase):
    def test_collect_reads_every_page(self) -> None:
        runs = api_runs(250)
        jobs = {r["id"]: [job(30)] for r in runs}
        api = FakeApi(runs, jobs)
        data = ci_usage.collect(api, REPOSITORY, dt.date(2026, 12, 1), dt.date(2026, 12, 1))
        self.assertEqual(len(data["runs"]), 250)
        self.assertTrue(all(len(item["jobs"]) == 1 for item in data["runs"]))
        self.assertTrue(data["private"])
        self.assertEqual(data["workflows"], {".github/workflows/ci.yml": "CI"})

    def test_a_window_over_the_cap_is_split(self) -> None:
        runs = api_runs(30)
        api = FakeApi(runs, {r["id"]: [] for r in runs}, cap=10)
        with unittest.mock.patch.object(ci_usage, "SEARCH_CAP", 10):
            data = ci_usage.collect(api, REPOSITORY, dt.date(2026, 12, 1),
                                    dt.date(2026, 12, 1))
        self.assertEqual(sorted(r["id"] for r in data["runs"]), list(range(1, 31)))
        self.assertGreater(sum("actions/runs?created" in p for p in api.paths), 3)

    def test_a_window_that_cannot_be_split_fails(self) -> None:
        runs = [dict(r, created_at="2026-12-01T00:00:00Z") for r in api_runs(5)]
        api = FakeApi(runs, {}, cap=2)
        with unittest.mock.patch.object(ci_usage, "SEARCH_CAP", 2), \
                self.assertRaisesRegex(RuntimeError, "more than"):
            ci_usage.collect(api, REPOSITORY, dt.date(2026, 12, 1), dt.date(2026, 12, 1))

    def test_a_short_page_fails_instead_of_reporting_a_partial_total(self) -> None:
        runs = api_runs(150)
        api = FakeApi(runs, {r["id"]: [] for r in runs}, short_page=2)
        with self.assertRaisesRegex(RuntimeError, "incomplete"):
            ci_usage.collect(api, REPOSITORY, dt.date(2026, 12, 1), dt.date(2026, 12, 1))

    def test_a_page_that_repeats_items_fails_instead_of_looping(self) -> None:
        def repeating(path: str) -> Any:
            return {"total_count": 3, "jobs": [{"id": 1}]}
        with self.assertRaisesRegex(RuntimeError, "read 1 of 3"):
            ci_usage.paged(repeating, "repos/x/y/actions/runs/1/jobs", "jobs")

    def test_only_get_requests_with_the_api_version(self) -> None:
        seen: list[Any] = []

        class Response(io.BytesIO):
            def __enter__(self) -> Response:
                return self

            def __exit__(self, *exc: object) -> None:
                return None

        def urlopen(request: Any, timeout: float) -> Response:
            seen.append(request)
            return Response(b'{"ok": true}')

        with unittest.mock.patch("urllib.request.urlopen", urlopen), \
                unittest.mock.patch.dict("os.environ", {"GITHUB_API_URL": "https://ghe.test/api"}):
            self.assertEqual(ci_usage.http_get("t")("repos/x/y"), {"ok": True})
        self.assertEqual(seen[0].get_method(), "GET")
        self.assertEqual(seen[0].full_url, "https://ghe.test/api/repos/x/y")
        self.assertEqual(seen[0].get_header("X-github-api-version"), ci_usage.API_VERSION)

    def test_server_errors_are_retried_and_client_errors_are_not(self) -> None:
        calls: list[int] = []

        def failing(code: int) -> Any:
            def urlopen(request: Any, timeout: float) -> Any:
                calls.append(code)
                raise urllib.error.HTTPError(request.full_url, code, "x", {}, None)  # type: ignore[arg-type]
            return urlopen

        for code, expected in ((502, 3), (404, 1)):
            calls.clear()
            with self.subTest(code=code), \
                    unittest.mock.patch("urllib.request.urlopen", failing(code)):
                with self.assertRaisesRegex(RuntimeError, f"HTTP {code}"):
                    ci_usage.http_get("t", sleep=lambda _: None)("repos/x/y")
                self.assertEqual(len(calls), expected)


class CommandTests(unittest.TestCase):
    def run_main(self, *args: str) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = ci_usage.main(list(args))
        return code, out.getvalue(), err.getvalue()

    def test_offline_report_writes_json_csv_and_markdown(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "export.json"
            source.write_text(json.dumps(export(run(1, ".github/workflows/ci.yml", job(61)))),
                              encoding="utf-8")
            out = Path(tmp) / "out"
            code, text, _ = self.run_main("--input", str(source), "--output-dir", str(out))
            self.assertEqual(code, 0)
            self.assertIn("Billed minutes: 2", text)
            report = json.loads((out / "report.json").read_text(encoding="utf-8"))
            self.assertEqual(report["totals"]["billed_minutes"], 2)
            with (out / "workflows.csv").open(encoding="utf-8") as handle:
                rows = list(csv.DictReader(handle))
            self.assertEqual(rows[0]["billed_minutes"], "2")
            self.assertEqual((out / "summary.md").read_text(encoding="utf-8"), text)
            code, text, _ = self.run_main("--input", str(source), "--output-dir", str(out),
                                          "--compare", str(out / "report.json"))
            self.assertEqual(code, 0)
            self.assertIn("## Change", text)

    def test_live_read_requires_a_token(self) -> None:
        with unittest.mock.patch.dict("os.environ", {"GITHUB_TOKEN": ""}):
            code, _, err = self.run_main("--repository", REPOSITORY, "--since", "2026-12-01")
        self.assertEqual(code, 2)
        self.assertIn("GITHUB_TOKEN", err)

    def test_invalid_price_table_fails(self) -> None:
        bad = [{"source": "s", "retrieved": "2026-12-28", "currency": "USD",
                "per_minute": {"linux": -1}},
               {"source": "s", "retrieved": "2026-12-28", "currency": "USD",
                "per_minute": {"gpu": 1}},
               {"source": "s", "currency": "USD", "per_minute": {}},
               {"source": "s", "retrieved": "yesterday", "currency": "USD", "per_minute": {}}]
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "export.json"
            source.write_text(json.dumps(export()), encoding="utf-8")
            for table in bad:
                prices = Path(tmp) / "prices.json"
                prices.write_text(json.dumps(table), encoding="utf-8")
                with self.subTest(table=table):
                    code, _, err = self.run_main("--input", str(source), "--prices",
                                                 str(prices), "--output-dir", tmp)
                    self.assertEqual(code, 2)
                    self.assertIn("ERROR", err)

    def test_arguments_are_validated(self) -> None:
        for args in (["--repository", "not a repo", "--since", "2026-12-01"],
                     ["--repository", REPOSITORY],
                     ["--repository", REPOSITORY, "--since", "2026-12-02",
                      "--until", "2026-12-01"]):
            with self.subTest(args=args), contextlib.redirect_stderr(io.StringIO()), \
                    self.assertRaises(SystemExit):
                ci_usage.main(args)

    def test_the_default_price_table_is_valid_and_dated(self) -> None:
        self.assertIn("docs.github.com", PRICES["source"])
        self.assertEqual(set(PRICES["per_minute"]) - set(ci_usage.SKUS), set())


if __name__ == "__main__":
    unittest.main()
