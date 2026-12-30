#!/usr/bin/env python3
"""Choose the CodeQL languages that a pull request needs analyzed.

The CodeQL workflow analyzes every language on each push to the default
branch, on its weekly schedule and on manual runs. On a pull request it
analyzes only the languages whose files the pull request changes, as this
tool decides from the pull request's list of changed files:

- python: ``.py``, ``.pyi`` and ``.pyw`` files, ``pyproject.toml``,
  ``setup.cfg``, ``setup.py`` and ``requirements*.txt``;
- javascript-typescript: the JavaScript, TypeScript, HTML and Vue sources, and
  every ``.json``, ``.yml`` and ``.yaml`` file, which CodeQL's JavaScript
  extractor also reads;
- actions: the files under ``.github/workflows/`` and ``.github/actions/``,
  and any ``action.yml`` or ``action.yaml``.

A file of a type that no language reads (Markdown, the VBA sources, plain
text other than requirements, CSV, images, Git and editor settings, LICENSE
and VERSION) selects no language. Every language is analyzed when the choice
cannot be made with certainty:

- a file of any other type, or a rename between files of different
  languages;
- a change to the CodeQL workflow, to a CodeQL configuration under
  ``.github/codeql/``, or to this tool;
- the list of changed files cannot be read, is incomplete (GitHub lists at
  most 3,000), or the pull request's head moved while it was read.

It prints the chosen languages as a JSON list in a fixed order, and with
--summary appends a table of every language, analyzed or not affected, with
the files that selected it. It never fails a run: the workflow analyzes every
language when this tool exits with an error.

Exit codes: 0 with a choice printed, 2 on a usage error.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.request
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any

API = "https://api.github.com"
LANGUAGES = ("actions", "javascript-typescript", "python")
# GitHub lists at most this many files of a pull request.
FILE_LIMIT = 3000
PAGE_SIZE = 100

ALL = "all"
NONE = "none"
PYTHON_SUFFIXES = {".py", ".pyi", ".pyw"}
PYTHON_NAMES = {"pyproject.toml", "setup.cfg", "setup.py"}
JAVASCRIPT_SUFFIXES = {".js", ".mjs", ".cjs", ".jsx", ".ts", ".tsx", ".mts", ".cts", ".vue",
                       ".html", ".htm", ".xhtml", ".json", ".yml", ".yaml"}
ACTIONS_FOLDERS = (".github/workflows/", ".github/actions/")
ACTIONS_NAMES = {"action.yml", "action.yaml"}
# Read by no language: a change to these alone needs no analysis.
UNSCANNED_SUFFIXES = {".md", ".bas", ".cls", ".frm", ".txt", ".csv", ".png", ".jpg", ".jpeg",
                      ".gif", ".ico"}
UNSCANNED_NAMES = {".gitignore", ".gitattributes", ".editorconfig", "LICENSE", "VERSION"}
# A change to any of these changes the analysis or this choice itself.
EVERY_LANGUAGE = (".github/workflows/codeql.yml", ".github/workflows/codeql.yaml",
                  "tools/codeql_languages.py")
EVERY_LANGUAGE_FOLDERS = (".github/codeql/",)

Fetch = Callable[[str], Any]


class ListError(Exception):
    """The changed files cannot be listed with certainty."""


def families(path: str) -> set[str]:
    """The languages a change to path needs analyzed: a subset of LANGUAGES, {ALL} or set()."""
    posix = PurePosixPath(path)
    name, suffix = posix.name, posix.suffix.lower()
    if path in EVERY_LANGUAGE or path.startswith(EVERY_LANGUAGE_FOLDERS):
        return {ALL}
    found = set()
    if suffix in PYTHON_SUFFIXES or name in PYTHON_NAMES \
            or (name.startswith("requirements") and suffix == ".txt"):
        found.add("python")
    if suffix in JAVASCRIPT_SUFFIXES:
        found.add("javascript-typescript")
    if path.startswith(ACTIONS_FOLDERS) or name in ACTIONS_NAMES:
        found.add("actions")
    if found:
        return found
    if suffix in UNSCANNED_SUFFIXES or name in UNSCANNED_NAMES:
        return set()
    return {ALL}


@dataclass
class Choice:
    languages: list[str]
    # The files that selected each language, or the reason every language runs.
    reasons: dict[str, list[str]] = field(default_factory=dict)
    every: str = ""


def choose(changes: Iterable[Mapping[str, Any]]) -> Choice:
    """The languages for a pull request's changed files, as the REST API lists them."""
    reasons: dict[str, list[str]] = {language: [] for language in LANGUAGES}
    for change in changes:
        path = str(change["filename"])
        selected = families(path)
        previous = change.get("previous_filename")
        if previous is not None:
            before = families(str(previous))
            if before != selected:
                return Choice(list(LANGUAGES), every=f"{previous} was renamed to {path}, "
                                                      "a file of another language")
        if ALL in selected:
            return Choice(list(LANGUAGES), every=f"{path} changed")
        for language in selected:
            reasons[language].append(path)
    languages = [language for language in LANGUAGES if reasons[language]]
    return Choice(languages, {language: files for language, files in reasons.items() if files})


def list_changes(repository: str, number: int, head: str, fetch: Fetch) -> list[Any]:
    """Every changed file of the pull request at head; ListError if the list is not certain."""
    base = f"repos/{repository}/pulls/{number}"
    changes: list[Any] = []
    for page in range(1, FILE_LIMIT // PAGE_SIZE + 1):
        batch = fetch(f"{base}/files?per_page={PAGE_SIZE}&page={page}")
        if not isinstance(batch, list) or not all(
                isinstance(item, dict) and isinstance(item.get("filename"), str) for item in batch):
            raise ListError(f"page {page} of the changed files is malformed")
        changes += batch
        if len(batch) < PAGE_SIZE:
            break
    pull = fetch(base)
    if not isinstance(pull, dict):
        raise ListError("the pull request cannot be read")
    current = (pull.get("head") or {}).get("sha")
    if current != head:
        raise ListError(f"the head moved from {head} to {current} while the files were listed")
    count = pull.get("changed_files")
    if count != len(changes):
        raise ListError(f"{len(changes)} files listed, the pull request changes {count}")
    if count >= FILE_LIMIT:
        raise ListError(f"GitHub lists at most {FILE_LIMIT} changed files")
    return changes


def api_fetch(token: str, api: str) -> Fetch:
    def fetch(path: str) -> Any:
        request = urllib.request.Request(f"{api}/{path}", headers={
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {token}",
            "X-GitHub-Api-Version": "2022-11-28",
        })
        with urllib.request.urlopen(request, timeout=30) as response:
            return json.load(response)
    return fetch


def summary(choice: Choice) -> str:
    lines = ["### CodeQL languages for this pull request", ""]
    if choice.every:
        lines += [f"Every language is analyzed: {choice.every}.", ""]
    lines += ["| Language | Analyzed | Why |", "| --- | --- | --- |"]
    for language in LANGUAGES:
        if choice.every:
            lines.append(f"| `{language}` | yes | every language |")
        elif language in choice.languages:
            files = choice.reasons[language]
            shown = ", ".join(f"`{path}`" for path in files[:5])
            more = f" and {len(files) - 5} more" if len(files) > 5 else ""
            lines.append(f"| `{language}` | yes | {shown}{more} |")
        else:
            lines.append(f"| `{language}` | no | not affected |")
    return "\n".join(lines) + "\n"


def from_event(path: Path) -> tuple[int, str]:
    event = json.loads(path.read_text(encoding="utf-8"))
    pull = event["pull_request"]
    number, head = pull["number"], pull["head"]["sha"]
    if not isinstance(number, int) or not isinstance(head, str):
        raise ValueError("the event's pull request has no number or head")
    return number, head


def run(repository: str, number: int, head: str, fetch: Fetch) -> Choice:
    try:
        changes = list_changes(repository, number, head, fetch)
    except (ListError, OSError, ValueError, urllib.error.URLError) as error:
        return Choice(list(LANGUAGES), every=f"the changed files cannot be listed ({error})")
    return choose(changes)


def parse_args(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--event", type=Path, required=True,
                        help="the pull_request event file (GITHUB_EVENT_PATH)")
    parser.add_argument("--repository", required=True, help="OWNER/NAME")
    parser.add_argument("--summary", type=Path, help="a Markdown file to append the table to")
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        number, head = from_event(args.event)
    except (OSError, ValueError, KeyError, TypeError) as error:
        print(f"codeql-languages: cannot read the event: {error}", file=sys.stderr)
        return 2
    token = os.environ.get("GITHUB_TOKEN", "")
    api = os.environ.get("GITHUB_API_URL", API).rstrip("/")
    choice = run(args.repository, number, head, api_fetch(token, api))
    if args.summary:
        with args.summary.open("a", encoding="utf-8") as handle:
            handle.write(summary(choice))
    print(json.dumps(choice.languages))
    return 0


if __name__ == "__main__":
    sys.exit(main())
