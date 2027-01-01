"""Tests for tools/codeql_languages.py: the CodeQL languages of a pull request."""

from __future__ import annotations

import io
import json
import sys
import tempfile
import unittest
import unittest.mock
import urllib.error
from contextlib import redirect_stdout
from email.message import Message
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))

import codeql_languages  # noqa: E402

EVERY = ["actions", "javascript-typescript", "python"]
HEAD = "a" * 40
REPOSITORY = "owner/name"


def change(path: str, previous: str | None = None) -> dict[str, str]:
    item = {"filename": path, "status": "modified"}
    if previous is not None:
        item.update(status="renamed", previous_filename=previous)
    return item


class FakeApi:
    """The two REST endpoints the tool reads, for a pull request with the given files."""

    def __init__(self, changes: list[dict[str, str]], head: str = HEAD,
                 count: int | None = None) -> None:
        self.changes, self.head = changes, head
        self.count = len(changes) if count is None else count
        self.requests: list[str] = []

    def __call__(self, path: str) -> Any:
        self.requests.append(path)
        base = f"repos/{REPOSITORY}/pulls/7"
        if path == base:
            return {"head": {"sha": self.head}, "changed_files": self.count}
        prefix = f"{base}/files?per_page=100&page="
        if path.startswith(prefix):
            page = int(path.removeprefix(prefix))
            return self.changes[(page - 1) * 100:page * 100]
        raise AssertionError(f"unexpected request {path}")


def languages(*paths: str) -> list[str]:
    return codeql_languages.choose([change(path) for path in paths]).languages


class FamilyTest(unittest.TestCase):
    def test_each_path_family_selects_its_language(self) -> None:
        cases = {
            "tools/check_repository.py": ["python"],
            "src/module.pyi": ["python"],
            "pyproject.toml": ["python"],
            "tools/requirements-quality-ci.txt": ["python"],
            ".github/scripts/labels-sync.mjs": ["javascript-typescript"],
            "web/app.ts": ["javascript-typescript"],
            "page.html": ["javascript-typescript"],
            ".github/labels.json": ["javascript-typescript"],
            ".github/dependabot.yml": ["javascript-typescript"],
            ".github/workflows/repository-integrity.yml": ["actions", "javascript-typescript"],
            ".github/actions/setup/action.yml": ["actions", "javascript-typescript"],
            "nested/action.yaml": ["actions", "javascript-typescript"],
        }
        for path, expected in cases.items():
            with self.subTest(path=path):
                self.assertEqual(languages(path), expected)

    def test_a_python_only_pull_request_analyzes_only_python(self) -> None:
        choice = codeql_languages.choose([change("tools/a.py"), change("tests/test_a.py"),
                                          change("CHANGELOG.md")])
        self.assertEqual(choice.languages, ["python"])
        self.assertEqual(choice.every, "")
        table = codeql_languages.summary(choice)
        self.assertIn("| `python` | yes | `tools/a.py`, `tests/test_a.py` |", table)
        self.assertIn("| `actions` | no | not affected |", table)
        self.assertIn("| `javascript-typescript` | no | not affected |", table)

    def test_a_workflow_change_analyzes_actions(self) -> None:
        self.assertIn("actions", languages(".github/workflows/labels-sync.yml"))

    def test_files_no_language_reads_select_none(self) -> None:
        self.assertEqual(languages("modules/TEST_Relations.bas", "notes.txt", "data/cases.csv",
                                   "LICENSE", "VERSION", ".gitignore", "README.md"), [])
        table = codeql_languages.summary(codeql_languages.choose([change("x.bas")]))
        self.assertEqual(table.count("not affected"), 3)

    def test_an_unknown_file_type_analyzes_every_language(self) -> None:
        for path in ("docs/assets/social-preview.svg", "build.sh", "Makefile", "lib.rs"):
            with self.subTest(path=path):
                choice = codeql_languages.choose([change("tools/a.py"), change(path)])
                self.assertEqual(choice.languages, EVERY)
                self.assertEqual(choice.every, f"{path} changed")

    def test_the_analysis_or_its_chooser_changing_analyzes_every_language(self) -> None:
        for path in (".github/workflows/codeql.yml", ".github/codeql/config.yml",
                     "tools/codeql_languages.py"):
            with self.subTest(path=path):
                self.assertEqual(languages(path), EVERY)

    def test_a_rename_across_languages_analyzes_every_language(self) -> None:
        choice = codeql_languages.choose([change("tools/helper.js", previous="tools/helper.py")])
        self.assertEqual(choice.languages, EVERY)
        self.assertIn("tools/helper.py was renamed to tools/helper.js", choice.every)

    def test_a_rename_within_a_language_analyzes_that_language(self) -> None:
        choice = codeql_languages.choose([change("tools/new.py", previous="tools/old.py")])
        self.assertEqual(choice.languages, ["python"])


class ListTest(unittest.TestCase):
    def test_every_page_is_read_and_the_count_must_match(self) -> None:
        changes = [change(f"tools/m{index}.py") for index in range(250)]
        api = FakeApi(changes)
        choice = codeql_languages.run(REPOSITORY, 7, HEAD, api)
        self.assertEqual(choice.languages, ["python"])
        self.assertEqual(len(choice.reasons["python"]), 250)
        self.assertEqual(sum("/files?" in request for request in api.requests), 3)

    def test_a_list_shorter_than_the_pull_request_analyzes_every_language(self) -> None:
        choice = codeql_languages.run(REPOSITORY, 7, HEAD, FakeApi([change("a.py")], count=2))
        self.assertEqual(choice.languages, EVERY)
        self.assertIn("1 files listed, the pull request changes 2", choice.every)

    def test_a_head_that_moved_analyzes_every_language(self) -> None:
        choice = codeql_languages.run(REPOSITORY, 7, HEAD, FakeApi([change("a.py")], head="b" * 40))
        self.assertEqual(choice.languages, EVERY)
        self.assertIn("the head moved", choice.every)

    def test_the_file_limit_analyzes_every_language(self) -> None:
        changes = [change(f"m{index}.py") for index in range(codeql_languages.FILE_LIMIT)]
        choice = codeql_languages.run(REPOSITORY, 7, HEAD, FakeApi(changes))
        self.assertEqual(choice.languages, EVERY)
        self.assertIn("at most 3000", choice.every)

    def test_a_failed_or_malformed_listing_analyzes_every_language(self) -> None:
        def refused(path: str) -> Any:
            raise urllib.error.HTTPError(path, 403, "Forbidden", Message(), None)

        def malformed(path: str) -> Any:
            return {"message": "not a list"}
        def unnamed(path: str) -> Any:
            return [{"name": "no filename"}]
        for fetch in (refused, malformed, unnamed):
            with self.subTest(fetch=fetch):
                choice = codeql_languages.run(REPOSITORY, 7, HEAD, fetch)
                self.assertEqual(choice.languages, EVERY)
                self.assertIn("cannot be listed", choice.every)


class MainTest(unittest.TestCase):
    def test_main_prints_the_languages_and_appends_the_summary(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            event, table = Path(folder, "event.json"), Path(folder, "summary.md")
            event.write_text(json.dumps({"pull_request": {"number": 7, "head": {"sha": HEAD}}}),
                             encoding="utf-8")
            table.write_text("before\n", encoding="utf-8")
            api = FakeApi([change("tools/a.py")])
            output = io.StringIO()
            with unittest.mock.patch.object(codeql_languages, "api_fetch", return_value=api), \
                    redirect_stdout(output):
                code = codeql_languages.main(["--event", str(event), "--repository", REPOSITORY,
                                              "--summary", str(table)])
            self.assertEqual(code, 0)
            self.assertEqual(json.loads(output.getvalue()), ["python"])
            text = table.read_text(encoding="utf-8")
            self.assertTrue(text.startswith("before\n### CodeQL languages for this pull request"))

    def test_main_fails_on_an_event_without_a_pull_request(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            event = Path(folder, "event.json")
            event.write_text(json.dumps({"push": {}}), encoding="utf-8")
            with redirect_stdout(io.StringIO()), unittest.mock.patch("sys.stderr", io.StringIO()):
                self.assertEqual(codeql_languages.main(["--event", str(event),
                                                        "--repository", REPOSITORY]), 2)


if __name__ == "__main__":
    unittest.main()
