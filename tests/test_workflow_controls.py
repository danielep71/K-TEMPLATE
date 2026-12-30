"""Governance invariants of the workflows and Dependabot, read with a real YAML parser.

The parser is pinned in .github/requirements.txt; install it with
``python -m pip install -r .github/requirements.txt``. Without it the tests
are skipped locally and fail in GitHub Actions.
"""

# mypy checks the bodies of these tests but does not require them to be annotated.
# mypy: disallow-untyped-defs=False, disallow-incomplete-defs=False, disallow-untyped-calls=False

import contextlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
import unittest.mock
from datetime import datetime, timezone
from email.message import Message
from pathlib import Path
from typing import Any
from urllib.error import HTTPError

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'tests'))
sys.path.insert(0, str(ROOT / 'tools'))

import check_repository  # noqa: E402
import runner_routing  # noqa: E402

try:
    import strict_yaml
    import yaml
except ImportError:  # pragma: no cover - exercised only without the parser
    yaml = None

WORKFLOWS = ROOT / '.github/workflows'
REQUIRED_JOB = ('repository-integrity.yml', 'repository-integrity')
REQUIRED_CHECK = 'Repository integrity'
MINIMUM_JOB = ('minimum-python.yml', 'minimum-python')
# The only jobs that may write, and what each may write.
WRITE_PERMISSIONS = {
    ('labels-sync.yml', 'reconcile'): {'issues'},
    ('traffic-history.yml', 'collect'): {'contents'},
    ('traffic-history.yml', 'alert'): {'issues'},
    ('pr-milestones.yml', 'reconcile'): {'pull-requests'},
    ('codeql.yml', 'analyze'): {'security-events'},
    ('scorecard.yml', 'analysis'): {'id-token', 'security-events'},
    ('release.yml', 'attest'): {'id-token', 'attestations'},
    ('release.yml', 'draft'): {'contents'},
}
# The only jobs on the 1-CPU ubuntu-slim container runner: short jobs that need
# no Docker and no privileged operation. Its job timeout is 15 minutes
# (docs/repo_governance/CI_USAGE.md#runner-classes).
SLIM_JOBS = {
    ('closing-keywords.yml', 'check'),
    ('codeql.yml', 'availability'),
    ('issue-triage.yml', 'audit'),
    ('labels-drift.yml', 'detect'),
    ('labels-sync.yml', 'reconcile'),
    ('link-check.yml', 'external'),
    ('pr-milestones.yml', 'reconcile'),
    ('pr-milestones.yml', 'watch'),
    ('scorecard.yml', 'visibility'),
    ('settings-drift.yml', 'detect'),
    ('traffic-history.yml', 'alert'),
    ('traffic-history.yml', 'collect'),
}
SLIM_TIMEOUT = 15
# The runner architecture: its job placement table lists every job
# (docs/repo_governance/RUNNERS.md#-job-placement).
RUNNER_GUIDE = 'docs/repo_governance/RUNNERS.md'
RUNNER_CLASSES = {'ubuntu-slim': 'A', 'ubuntu-24.04': 'D'}
# The jobs that stay GitHub-hosted in every profile (RUNNERS.md#fixed-placements).
FIXED_PLACEMENTS = {
    ('codeql.yml', 'analyze'),
    ('codeql.yml', 'analyze-pr'),
    ('scorecard.yml', 'analysis'),
    ('release.yml', 'verify'),
    ('release.yml', 'build'),
    ('release.yml', 'attest'),
    ('release.yml', 'draft'),
}
# The concurrency rule of each workflow, by family
# (docs/repo_governance/CI_USAGE.md#-concurrency). Every workflow belongs to one family.
CONCURRENCY_FAMILIES = {
    # A newer run of the same pull request cancels the one it supersedes.
    'pull-request': {'closing-keywords.yml'},
    # A pull request's runs as above; every push or manual run has a group of
    # its own and is never cancelled nor queued: it is the evidence of its commit.
    'pull-request-and-evidence': {'codeql.yml', 'minimum-python.yml', 'repository-integrity.yml'},
    # A run that writes, or is release evidence, is never cancelled; a newer
    # run waits.
    'writer': {'issue-triage.yml', 'labels-sync.yml', 'pr-milestones.yml', 'release.yml',
               'traffic-history.yml'},
    # A read-only report: a newer run reports the same or a newer state, so it
    # cancels the one it supersedes.
    'report': {'labels-drift.yml', 'link-check.yml', 'scorecard.yml', 'settings-drift.yml'},
}
PULL_REQUEST_ONLY = "${{ github.event_name == 'pull_request' }}"


def concurrency_problems(family, concurrency):
    """Why a workflow's concurrency block breaks its family's rule; empty if it keeps it."""
    group, cancel = str(concurrency.get('group', '')), concurrency.get('cancel-in-progress')
    problems = []
    if family in ('pull-request', 'pull-request-and-evidence') \
            and 'github.event.pull_request.number' not in group:
        problems.append('the group does not name the pull request')
    if family == 'pull-request' and cancel is not True:
        problems.append('a superseded pull request run is not cancelled')
    if family == 'pull-request-and-evidence':
        if cancel != PULL_REQUEST_ONLY:
            problems.append(f'cancel-in-progress must be {PULL_REQUEST_ONLY}')
        if 'github.run_id' not in group or 'github.ref' in group:
            problems.append('a push or manual run does not have a group of its own')
    if family == 'writer' and cancel is not False:
        problems.append('a writer can be cancelled')
    if family == 'report' and cancel is not True:
        problems.append('a superseded report is not cancelled')
    return problems


# The retention of every artifact a workflow uploads, by the prefix of its
# name; CI_USAGE.md#-caches-and-artifact-retention says where its evidence is
# kept. A shorter retention needs that note first.
ARTIFACT_RETENTION = {
    ('codeql.yml', 'codeql-pr-'): 30,
    ('issue-triage.yml', 'issue-triage-'): 30,
    ('labels-drift.yml', 'label-drift-'): 30,
    ('release.yml', 'release-dist-'): 30,
    ('repository-integrity.yml', 'integrity-'): 30,
    ('scorecard.yml', 'scorecard-'): 30,
}
CI_USAGE_GUIDE = 'docs/repo_governance/CI_USAGE.md'


# The security controls a repository may not have. For each: the step that
# decides, the jobs it gates and the capability its NOT AVAILABLE summary line
# names (docs/repo_governance/PRIVATE_REPOSITORIES.md). A gated job whose skip
# path writes no such line would read as a pass.
CAPABILITY_GATES = {
    'code scanning': ('codeql.yml', 'availability', 'Check visibility and opt-in',
                      ['analyze', 'analyze-pr']),
    'OpenSSF Scorecard': ('scorecard.yml', 'visibility', 'Read the repository visibility',
                          ['analysis']),
    'build provenance attestation': ('release.yml', 'draft', 'Create the draft release',
                                     ['attest']),
}
# Hosts that are GitHub itself.
GITHUB_HOSTS = {'github.com', 'api.github.com'}
# Every action a workflow uses, and where it sends data. Only an action marked
# PUBLIC_ONLY sends anything outside GitHub, and its job runs only on a public
# repository.
PUBLIC_ONLY = 'publishes outside GitHub: public repositories only'
ACTION_DESTINATIONS = {
    'actions/attest-build-provenance': "GitHub; a private repository's attestation stays in "
                                       "GitHub's own Sigstore instance",
    'actions/checkout': 'GitHub',
    'actions/create-github-app-token': 'GitHub',
    'actions/download-artifact': 'GitHub',
    'actions/setup-node': 'downloads Node.js; sends nothing',
    'actions/setup-python': 'downloads Python; sends nothing',
    'actions/upload-artifact': 'GitHub',
    'github/codeql-action/analyze': 'GitHub',
    'github/codeql-action/init': 'GitHub',
    'github/codeql-action/upload-sarif': 'GitHub',
    'ossf/scorecard-action': PUBLIC_ONLY,
}
# Every run step that reaches the network outside GitHub's own tools, and
# what it sends. None sends repository content, reports or metadata.
OUTBOUND_STEPS = {
    ('link-check.yml', 'external', 'Check relative links, anchors and external links'):
        "requests each external link of the Markdown files; sends only the request, and "
        "never requests this repository's own URLs",
    ('minimum-python.yml', 'minimum-python', 'Install pinned configuration parser'):
        'downloads a hash-locked package from PyPI',
    ('repository-integrity.yml', 'repository-integrity', 'Install pinned configuration parser'):
        'downloads a hash-locked package from PyPI',
    ('repository-integrity.yml', 'repository-integrity',
     'Install hash-locked Python quality tools'): 'downloads hash-locked packages from PyPI',
    ('repository-integrity.yml', 'repository-integrity', 'Install checksum-verified actionlint'):
        'downloads a checksum-verified release from github.com',
    ('traffic-history.yml', 'collect', 'Fetch traffic from the GitHub API'):
        'reads the GitHub REST API',
}
NETWORK_COMMANDS = re.compile(r'\b(?:curl|wget|nc|scp|rsync|ssh|ftp|npm|npx)\b|pip install'
                              r'|--external')
UPLOAD_OPTIONS = re.compile(r'(?:^|\s)(?:-T|--upload-file|-d|--data[\w-]*|-F|--form[\w-]*'
                            r'|--post[\w-]*|-X\s*(?:POST|PUT|PATCH))(?=\s|=|$)')


PINNED = re.compile(r'^[\w.-]+/[\w.-]+(/[\w./-]+)?@[0-9a-f]{40}$')
DOCKER_PINNED = re.compile(r'^docker://[^@\s]+@sha256:[0-9a-f]{64}$')
# The version a pin stands for, after it on the same line: "# v4.39.1".
VERSION_COMMENT = r'[ \t]+#[ \t]*v?\d+(\.\d+){0,3}\b'
ACTION_FILES = ('action.yml', 'action.yaml')


def load(path):
    document = strict_yaml.load(path.read_text(encoding='utf-8'))
    # YAML 1.1 reads the bare key "on" as True.
    if True in document:
        document['on'] = document.pop(True)
    return document


def workflow_paths(root=ROOT):
    folder = root / '.github/workflows'
    return sorted([*folder.glob('*.yml'), *folder.glob('*.yaml')])


def workflows():
    return {path.name: load(path) for path in workflow_paths()}


def hosted_label(workflow, job_id, job):
    """The GitHub-hosted label of a job: its runs-on, or for a job the runner
    allowlist routes, the label its runs-on expression falls back to."""
    allowlist = runner_routing.load()
    route = allowlist.route(workflow, job_id)
    if route and ' '.join(str(job.get('runs-on')).split()) == runner_routing.expression(
            allowlist, route):
        return allowlist.classes[route.hosted]
    return job.get('runs-on')


def runner_placement(text=None):
    """The rows of the job placement table of the runner guide, by workflow and job."""
    if text is None:
        text = (ROOT / RUNNER_GUIDE).read_text(encoding='utf-8')
    block = re.search(r'<!-- BEGIN job-placement -->\n(.*?)<!-- END job-placement -->',
                      text, re.S)
    assert block, 'the job placement table has lost its markers'
    rows = {}
    for line in block[1].splitlines()[2:]:
        cells = [cell.strip() for cell in line.strip().strip('|').split('|')]
        assert len(cells) == 6, f'malformed row: {line}'
        name, job, runner, klass, move, reason = cells
        key = (name.strip('`'), job.strip('`'))
        assert key not in rows, f'{key} is placed twice'
        rows[key] = {'runner': runner.strip('`'), 'class': klass, 'move': move,
                     'reason': reason}
    return rows


class Source:
    """The raw text of one workflow or action file, with the uses: lines read so far.

    YAML drops comments, so each reference's version comment is read from its own
    line of the raw text, occurrence by occurrence: the n-th time a reference is
    parsed, the n-th line that writes it must carry the comment. A reference
    written in a form this does not match, such as a flow mapping, has fewer such
    lines than occurrences and fails the check, so the rule fails closed."""

    def __init__(self, text):
        self.text = text
        self.seen = {}

    def has_version_comment(self, reference, key='uses'):
        quoted = rf'(?P<q>[\'"]?){re.escape(reference)}(?P=q)'
        lines = re.finditer(rf'(?m)^[ \t-]*["\']?{key}["\']?:[ \t]*{quoted}(?P<rest>[^\n]*)$',
                            self.text)
        commented = [re.match(VERSION_COMMENT, line['rest']) is not None for line in lines]
        index = self.seen.get((key, reference), 0)
        self.seen[(key, reference)] = index + 1
        return index < len(commented) and commented[index]


def reference_problems(where, reference, source, root, seen, key='uses'):
    """The problems of one reference, following a local action into its metadata."""
    if not isinstance(reference, str) or not reference:
        return [f'{where}: {key}: is not a reference']
    if reference.startswith('./'):
        return local_problems(where, reference, root, seen)
    if reference.startswith('docker://'):
        problems = [] if DOCKER_PINNED.match(reference) else [
            f'{where}: {reference} is not pinned to an @sha256: digest']
    else:
        problems = [] if PINNED.match(reference) else [
            f'{where}: {reference} is not pinned to a full commit SHA']
    if not source.has_version_comment(reference, key):
        problems.append(f'{where}: {reference} has no version comment')
    return problems


def local_problems(where, reference, root, seen):
    """A local reusable workflow must exist; a local action is checked step by step."""
    target = (root / reference).resolve()
    # ./ is an action at the repository root, which is inside it.
    if target != root.resolve() and root.resolve() not in target.parents:
        return [f'{where}: {reference} is outside the repository']
    workflows_folder = (root / '.github/workflows').resolve()
    if target.suffix in ('.yml', '.yaml'):
        if target.parent != workflows_folder:
            return [f'{where}: {reference} is not in .github/workflows']
        # It is scanned as a workflow in its own right.
        return [] if target.is_file() else [f'{where}: {reference} does not exist']
    metadata = next((target / name for name in ACTION_FILES if (target / name).is_file()), None)
    if metadata is None:
        return [f'{where}: {reference} has no action.yml or action.yaml']
    if metadata in seen:
        return []  # Already checked, or a cycle: either way, nothing new to read.
    seen.add(metadata)
    source = Source(metadata.read_text(encoding='utf-8'))
    label = metadata.relative_to(root.resolve()).as_posix()
    runs = (load_text(source.text) or {}).get('runs') or {}
    problems = []
    for index, step in enumerate(runs.get('steps') or []):
        if isinstance(step, dict) and 'uses' in step:
            problems += reference_problems(f'{label} step {index + 1}', step['uses'], source,
                                           root, seen)
    image = runs.get('image')
    if isinstance(image, str) and image.startswith('docker://'):
        problems += reference_problems(f'{label} image', image, source, root, seen, 'image')
    return problems


def load_text(text):
    document = strict_yaml.load(text)
    if isinstance(document, dict) and True in document:
        document['on'] = document.pop(True)
    return document


def pin_problems(root=ROOT):
    """Every uses: reference reachable from the workflows of ``root`` that is not immutable.

    A remote action or reusable workflow is pinned to a full commit SHA and a
    Docker image to an @sha256: digest, each with a version comment; a local
    reusable workflow must exist in .github/workflows; a local action is followed
    into its action.yml, recursively and once."""
    problems = []
    seen: set[Path] = set()
    for path in workflow_paths(root):
        source = Source(path.read_text(encoding='utf-8'))
        document = load_text(source.text) or {}
        for job_id, job in (document.get('jobs') or {}).items():
            where = f'{path.name} job {job_id}'
            if 'uses' in job:
                problems += reference_problems(where, job['uses'], source, root, seen)
            for index, step in enumerate(job.get('steps') or []):
                if isinstance(step, dict) and 'uses' in step:
                    problems += reference_problems(f'{where} step {index + 1}', step['uses'],
                                                   source, root, seen)
    return problems


@unittest.skipIf(yaml is None and not os.environ.get('GITHUB_ACTIONS'),
                 'PyYAML is not installed: python -m pip install -r .github/requirements.txt')
class WorkflowControlTests(unittest.TestCase):
    def test_parser_is_available(self):
        self.assertIsNotNone(yaml, 'install .github/requirements.txt before running the tests')

    def test_duplicate_keys_are_rejected(self):
        self.assertEqual(strict_yaml.load('a: 1\nb: {c: 2}\n'), {'a': 1, 'b': {'c': 2}})
        for text in ('permissions: {}\npermissions:\n  contents: write\n',
                     'jobs:\n  build:\n    runs-on: a\n    runs-on: b\n'):
            with self.subTest(text=text), self.assertRaisesRegex(yaml.YAMLError, 'duplicate key'):
                strict_yaml.load(text)

    def test_repository_yaml_has_no_duplicate_keys(self):
        files = sorted([*ROOT.glob('.github/**/*.yml'), *ROOT.glob('.github/**/*.yaml')])
        self.assertTrue(any(path.parent.name == 'ISSUE_TEMPLATE' for path in files))
        for path in files:
            with self.subTest(path=path.relative_to(ROOT).as_posix()):
                strict_yaml.load(path.read_text(encoding='utf-8'))

    def test_actions_are_pinned_and_checkouts_drop_credentials(self):
        self.assertEqual(pin_problems(), [])
        for name, document in workflows().items():
            for job_id, job in document['jobs'].items():
                for step in job.get('steps', []):
                    if 'uses' not in step:
                        continue
                    with self.subTest(workflow=name, job=job_id, uses=step['uses']):
                        if step['uses'].startswith('actions/checkout@'):
                            self.assertIs((step.get('with') or {}).get('persist-credentials'), False)

    def test_pins_cover_every_reachable_reference(self):
        sha, digest = 'a' * 40, 'b' * 64
        pinned = f'actions/checkout@{sha} # v7.0.1'
        cases = {
            'pinned step, job-level call, local reusable workflow and local action': (
                {'.github/workflows/ci.yml': f'jobs:\n  build:\n    steps:\n      - uses: {pinned}\n'
                                             '      - uses: ./.github/actions/setup\n'
                                             f'  call:\n    uses: owner/repo/.github/workflows/x.yml@{sha} # v1\n'
                                             '  local:\n    uses: ./.github/workflows/called.yml\n',
                 '.github/workflows/called.yml': f'jobs:\n  run:\n    steps:\n      - uses: {pinned}\n',
                 '.github/actions/setup/action.yml': f'runs:\n  using: composite\n  steps:\n    - uses: {pinned}\n'},
                []),
            'unpinned job-level call': (
                {'.github/workflows/ci.yml': 'jobs:\n  call:\n    uses: owner/repo/.github/workflows/x.yml@main # v1\n'},
                ['ci.yml job call: owner/repo/.github/workflows/x.yml@main is not pinned to a full commit SHA']),
            'pin without a version comment': (
                {'.github/workflows/ci.yml': f'jobs:\n  build:\n    steps:\n      - uses: actions/checkout@{sha}\n'},
                [f'ci.yml job build step 1: actions/checkout@{sha} has no version comment']),
            'a flow mapping cannot show its comment, so it fails closed': (
                {'.github/workflows/ci.yml': f'jobs:\n  build:\n    steps:\n      - {{uses: "actions/checkout@{sha}"}} # v7\n'},
                [f'ci.yml job build step 1: actions/checkout@{sha} has no version comment']),
            'a repeated reference needs its own comment, on its own line': (
                {'.github/workflows/ci.yml': f'jobs:\n  build:\n    steps:\n      - uses: {pinned}\n'
                                             f'      - uses: actions/checkout@{sha}\n'
                                             f'      - uses: actions/checkout@{sha}\n'
                                             '        # v7.0.1\n'},
                [f'ci.yml job build step 2: actions/checkout@{sha} has no version comment',
                 f'ci.yml job build step 3: actions/checkout@{sha} has no version comment']),
            'an action at the repository root': (
                {'.github/workflows/ci.yml': 'jobs:\n  build:\n    steps:\n      - uses: ./\n',
                 'action.yml': 'runs:\n  using: composite\n  steps:\n    - uses: actions/checkout@v7 # v7\n'},
                ['action.yml step 1: actions/checkout@v7 is not pinned to a full commit SHA']),
            'unpinned step inside a local action': (
                {'.github/workflows/ci.yml': 'jobs:\n  build:\n    steps:\n      - uses: ./tools/setup\n',
                 'tools/setup/action.yaml': 'runs:\n  using: composite\n  steps:\n    - uses: actions/checkout@v7 # v7\n'},
                ['tools/setup/action.yaml step 1: actions/checkout@v7 is not pinned to a full commit SHA']),
            'Docker tag without a digest, in a step and in an action image': (
                {'.github/workflows/ci.yml': 'jobs:\n  build:\n    steps:\n      - uses: docker://alpine:3.20 # v3.20\n'
                                             f'      - uses: docker://alpine@sha256:{digest} # v3.20\n'
                                             '      - uses: ./box\n',
                 'box/action.yml': 'runs:\n  using: docker\n  image: docker://alpine:3.20 # v3.20\n'},
                ['ci.yml job build step 1: docker://alpine:3.20 is not pinned to an @sha256: digest',
                 'box/action.yml image: docker://alpine:3.20 is not pinned to an @sha256: digest']),
            'local actions that use each other are read once': (
                {'.github/workflows/ci.yml': 'jobs:\n  build:\n    steps:\n      - uses: ./a\n',
                 'a/action.yml': 'runs:\n  using: composite\n  steps:\n    - uses: ./b\n',
                 'b/action.yml': 'runs:\n  using: composite\n  steps:\n    - uses: ./a\n'},
                []),
            'missing or misplaced local references': (
                {'.github/workflows/ci.yml': 'jobs:\n  a:\n    uses: ./.github/workflows/missing.yml\n'
                                             '  b:\n    uses: ./other/x.yml\n'
                                             '  c:\n    steps:\n      - uses: ./no-action\n'
                                             '      - uses: ./../outside\n'},
                ['ci.yml job a: ./.github/workflows/missing.yml does not exist',
                 'ci.yml job b: ./other/x.yml is not in .github/workflows',
                 'ci.yml job c step 1: ./no-action has no action.yml or action.yaml',
                 'ci.yml job c step 2: ./../outside is outside the repository']),
        }
        for label, (files, expected) in cases.items():
            with self.subTest(case=label), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                for name, text in files.items():
                    (root / name).parent.mkdir(parents=True, exist_ok=True)
                    (root / name).write_text(text, encoding='utf-8')
                self.assertEqual(pin_problems(root), expected)

    def test_every_job_has_a_timeout_and_permissions_are_explicit(self):
        for name, document in workflows().items():
            with self.subTest(workflow=name):
                self.assertIn('permissions', document)
            for job_id, job in document['jobs'].items():
                # A job that calls a reusable workflow cannot set a timeout; the
                # jobs of a local one are checked in its own file.
                if 'uses' in job:
                    continue
                with self.subTest(workflow=name, job=job_id):
                    self.assertIsInstance(job.get('timeout-minutes'), int)

    def test_only_the_listed_jobs_run_on_the_slim_runner(self):
        found = set()
        for name, document in workflows().items():
            for job_id, job in document['jobs'].items():
                if 'uses' in job:
                    continue
                with self.subTest(workflow=name, job=job_id):
                    # One literal label per job, or the routing of the runner
                    # allowlist, so that this list sees every runner.
                    label = hosted_label(name, job_id, job)
                    self.assertIsInstance(label, str)
                    if label == 'ubuntu-slim':
                        found.add((name, job_id))
                        self.assertLessEqual(job['timeout-minutes'], SLIM_TIMEOUT)
                    else:
                        self.assertEqual(label, 'ubuntu-24.04')
        # A repository may delete an optional workflow, such as the traffic collection.
        self.assertEqual(found, {(name, job) for name, job in SLIM_JOBS
                                 if (WORKFLOWS / name).is_file()})
        # The required check, the analyses and the release keep the 2-core runner.
        documents = workflows()
        for name, job_id in (REQUIRED_JOB, MINIMUM_JOB, ('codeql.yml', 'analyze'),
                             ('codeql.yml', 'analyze-pr'), ('scorecard.yml', 'analysis'),
                             *(('release.yml', job) for job in documents['release.yml']['jobs'])):
            with self.subTest(standard=(name, job_id)):
                job = documents[name]['jobs'][job_id]
                self.assertEqual(hosted_label(name, job_id, job), 'ubuntu-24.04')

    def test_the_runner_guide_places_every_job(self):
        rows = runner_placement()
        found = {(name, job_id): job for name, document in workflows().items()
                 for job_id, job in document['jobs'].items() if 'uses' not in job}
        # A repository may delete an optional workflow; its rows then go too.
        self.assertEqual({key for key in rows if (WORKFLOWS / key[0]).is_file()}, set(found))
        for key, job in found.items():
            row = rows[key]
            with self.subTest(job=key):
                label = hosted_label(key[0], key[1], job)
                self.assertEqual(row['runner'], label)
                self.assertEqual(row['class'], RUNNER_CLASSES[label])
                self.assertTrue(row['reason'])
                # A job that writes, a fixed placement and a slim job never move.
                if key in WRITE_PERMISSIONS or key in FIXED_PLACEMENTS or key in SLIM_JOBS:
                    self.assertEqual(row['move'], '—')
                # A job moves exactly when the runner allowlist routes it.
                route = runner_routing.load().route(*key)
                self.assertEqual(row['move'], route.moves_to if route else '—')

    def test_runner_placement_rejects_a_missing_or_unknown_row(self):
        text = (ROOT / RUNNER_GUIDE).read_text(encoding='utf-8')
        row = '| `minimum-python.yml` | `minimum-python` |'
        self.assertIn(row, text)
        line = next(line for line in text.splitlines() if line.startswith(row))
        jobs = {(name, job_id) for name, document in workflows().items()
                for job_id, job in document['jobs'].items() if 'uses' not in job}
        self.assertEqual({key for key in runner_placement(text)
                          if (WORKFLOWS / key[0]).is_file()}, jobs)
        # The comparison of the placement test fails for a missing and an unknown row.
        without = runner_placement(text.replace(line + '\n', ''))
        self.assertEqual(jobs - set(without), {('minimum-python.yml', 'minimum-python')})
        extra = runner_placement(text.replace(line, line + '\n' + line.replace(
            '`minimum-python`', '`another`')))
        self.assertEqual(set(extra) - jobs, {('minimum-python.yml', 'another')})
        with self.assertRaisesRegex(AssertionError, 'twice'):
            runner_placement(text.replace(line, line + '\n' + line))
        with self.assertRaisesRegex(AssertionError, 'markers'):
            runner_placement(text.replace('<!-- END job-placement -->', ''))

    def test_only_the_listed_jobs_write(self):
        def writes(permissions):
            if permissions in ('write-all', 'read-all'):
                return {permissions}
            return {scope for scope, level in (permissions or {}).items() if level == 'write'}

        for name, document in workflows().items():
            with self.subTest(workflow=name, level='workflow'):
                self.assertEqual(writes(document['permissions']), set())
            for job_id, job in document['jobs'].items():
                with self.subTest(workflow=name, job=job_id):
                    self.assertEqual(writes(job.get('permissions')),
                                     WRITE_PERMISSIONS.get((name, job_id), set()))

    def test_required_check_runs_unconditionally_on_every_pull_request(self):
        name, job_id = REQUIRED_JOB
        document = workflows()[name]
        # A pull request to any base gets the required check, or it could never
        # merge. Pushes are filtered to the protected branches (next test).
        self.assertIn('pull_request', document['on'])
        self.assertFalse(document['on']['pull_request'],
                         'pull_request must have no branch or path filters')
        job = document['jobs'][job_id]
        self.assertNotIn('if', job)
        self.assertNotIn('strategy', job)
        # The rulesets require this name; tests/test_setup_repository.py checks the
        # settings file against it while the setup tooling is kept.
        self.assertEqual(job['name'], REQUIRED_CHECK)

    def test_every_workflow_declares_concurrency(self):
        for name, document in workflows().items():
            with self.subTest(workflow=name):
                self.assertTrue(document.get('concurrency', {}).get('group'))
                self.assertIn('cancel-in-progress', document['concurrency'])

    def test_each_workflow_keeps_the_concurrency_rule_of_its_family(self):
        present = set(workflows())
        families = [name for names in CONCURRENCY_FAMILIES.values() for name in names]
        self.assertEqual(len(families), len(set(families)), 'a workflow is in two families')
        # A new workflow needs a family; a deleted optional one is tolerated.
        self.assertEqual(present - set(families), set())
        for family, names in CONCURRENCY_FAMILIES.items():
            for name in sorted(names & present):
                with self.subTest(workflow=name, family=family):
                    self.assertEqual(
                        concurrency_problems(family, workflows()[name]['concurrency']), [])

    def test_the_concurrency_rule_rejects_a_cancelled_push_or_writer(self):
        documents = workflows()
        integrity = dict(documents[REQUIRED_JOB[0]]['concurrency'], **{'cancel-in-progress': True})
        self.assertIn(f'cancel-in-progress must be {PULL_REQUEST_ONLY}',
                      concurrency_problems('pull-request-and-evidence', integrity))
        shared = {'group': 'repository-integrity-${{ github.ref }}',
                  'cancel-in-progress': PULL_REQUEST_ONLY}
        self.assertEqual(concurrency_problems('pull-request-and-evidence', shared),
                         ['the group does not name the pull request',
                          'a push or manual run does not have a group of its own'])
        writer = dict(documents['labels-sync.yml']['concurrency'], **{'cancel-in-progress': True})
        self.assertEqual(concurrency_problems('writer', writer), ['a writer can be cancelled'])
        self.assertEqual(concurrency_problems('writer', {'group': 'x'}),
                         ['a writer can be cancelled'])
        stale = {'group': 'closing-keywords-${{ github.ref }}', 'cancel-in-progress': False}
        self.assertEqual(concurrency_problems('pull-request', stale),
                         ['the group does not name the pull request',
                          'a superseded pull request run is not cancelled'])

    def test_integrity_runs_on_pull_requests_and_on_protected_pushes_only(self):
        triggers = workflows()[REQUIRED_JOB[0]]['on']
        # A task branch's head is checked by its pull request run; a second
        # run on the push would only duplicate it.
        self.assertIsNone(triggers['pull_request'])
        # The default branch, by its name in this repository, and the release
        # branches. codeql_default_branch() in tools/check_repository.py checks
        # that the name is the default branch's, so a renamed one passes here.
        self.assertEqual(set(triggers['push']), {'branches'})
        branches = triggers['push']['branches']
        self.assertEqual(len(branches), 2, branches)
        self.assertIn('release/**', branches)
        default = next(name for name in branches if name != 'release/**')
        self.assertNotIn('*', default)
        self.assertIn('workflow_dispatch', triggers)

    def test_integrity_cancels_only_a_superseded_pull_request_run(self):
        concurrency = workflows()[REQUIRED_JOB[0]]['concurrency']
        # A pull request's runs share a group; every other run, a push to a
        # protected branch included, has its own and is never cancelled.
        self.assertIn("github.event_name == 'pull_request'", concurrency['group'])
        self.assertIn('github.event.pull_request.number', concurrency['group'])
        self.assertIn('github.run_id', concurrency['group'])
        self.assertNotIn('github.ref', concurrency['group'])
        self.assertEqual(concurrency['cancel-in-progress'],
                         "${{ github.event_name == 'pull_request' }}")

    def test_live_label_reconciliation_runs_only_on_the_default_branch(self):
        condition = workflows()['labels-sync.yml']['jobs']['reconcile']['if']
        self.assertEqual(condition,
                         "github.ref == format('refs/heads/{0}', "
                         "github.event.repository.default_branch)")

    def test_label_workflows_leave_pull_requests_to_repository_integrity(self):
        documents = workflows()
        # No pull request runs these workflows: Repository integrity runs their
        # offline commands on every pull request instead.
        expected = {'labels-sync.yml': ({'push', 'workflow_dispatch'}, ['reconcile']),
                    'labels-drift.yml': ({'schedule', 'workflow_dispatch'}, ['detect'])}
        for name, (triggers, jobs) in expected.items():
            with self.subTest(workflow=name):
                document = documents[name]
                self.assertEqual(set(document['on']), triggers)
                self.assertNotIn('pull_request', document['on'])
                self.assertNotIn('pull_request_target', document['on'])
                self.assertEqual(list(document['jobs']), jobs)
                self.assertNotIn('pull_request', str(document['jobs']))
        integrity = {' '.join(['node', *check.command[1:]])
                     for check in check_repository.checks(check_repository.Context(ROOT))
                     if check.command and len(check.command) > 1
                     and check.command[1].startswith('.github/scripts/')}
        offline = {'node .github/scripts/labels-sync.mjs --self-test',
                   'node .github/scripts/labels-sync.mjs --mode validate',
                   'node .github/scripts/labels-drift.mjs --self-test'}
        self.assertLessEqual(offline, integrity)
        # The live jobs still exercise the offline paths before reading GitHub.
        for name, job_id, command in (
                ('labels-sync.yml', 'reconcile', 'node .github/scripts/labels-sync.mjs --self-test'),
                ('labels-drift.yml', 'detect', 'node .github/scripts/labels-drift.mjs --self-test')):
            with self.subTest(workflow=name, command=command):
                runs = [step.get('run') for step in documents[name]['jobs'][job_id]['steps']]
                self.assertIn(command, runs)

    def test_scans_run_off_the_hour(self):
        # A weekly cron names one weekday; a daily one has * there.
        documents = workflows()
        for name, daily in (('labels-drift.yml', False), ('pr-milestones.yml', True),
                            ('issue-triage.yml', True)):
            with self.subTest(workflow=name):
                crons = [entry['cron'] for entry in documents[name]['on']['schedule']]
                self.assertEqual(len(crons), 1, crons)
                minute, hour, day, month, weekday = crons[0].split()
                self.assertNotIn(minute, ('0', '00'), 'schedule off the hour')
                self.assertRegex(minute, r'^\d{1,2}$')
                self.assertRegex(hour, r'^\d{1,2}$')
                self.assertEqual((day, month), ('*', '*'))
                if daily:
                    self.assertEqual(weekday, '*', f'{name} must run daily: {crons[0]}')
                else:
                    self.assertRegex(weekday, r'^[0-6]$', f'{name} must run weekly: {crons[0]}')

    def test_issue_triage_queues_its_runs_and_audits_every_open_issue(self):
        document = workflows()['issue-triage.yml']
        # A new event replaces the pending run, never the running one: no started
        # job is cancelled, and the last run of a burst starts after its last event.
        self.assertEqual(document['concurrency'],
                         {'group': 'issue-triage', 'cancel-in-progress': False})
        self.assertEqual(set(document['on']),
                         {'issues', 'milestone', 'schedule', 'workflow_dispatch'})
        # Every trigger runs the same full audit: no option narrows it to some issues.
        steps = document['jobs']['audit']['steps']
        audits = [step['run'] for step in steps if step.get('name') == 'Audit open issues']
        self.assertEqual(len(audits), 1)
        self.assertEqual(audits[0].split(), [
            'python', 'tools/check_issues.py', '--repository', '"$GITHUB_REPOSITORY"',
            '--output', 'test-results/issue-triage.json',
            '--summary', '"$GITHUB_STEP_SUMMARY"'])

    def test_milestone_scan_runs_daily_at_0317_utc(self):
        document = workflows()['pr-milestones.yml']
        self.assertEqual(document['on']['schedule'], [{'cron': '17 3 * * *'}])

    def test_label_pruning_sees_pull_requests(self):
        # Without pull-requests: read the issues API omits pull requests, so a
        # label only they carry would look unused and be deleted.
        permissions = workflows()['labels-sync.yml']['jobs']['reconcile']['permissions']
        self.assertEqual(permissions.get('pull-requests'), 'read')

    @unittest.skipUnless((WORKFLOWS / 'traffic-history.yml').is_file(),
                         '.github/workflows/traffic-history.yml does not exist')
    def test_traffic_app_credentials_stay_in_their_steps(self):
        jobs = workflows()['traffic-history.yml']['jobs']
        steps = jobs['collect']['steps']
        with_key = [step for step in steps if 'TRAFFIC_APP_PRIVATE_KEY' in str(step)]
        self.assertEqual([step['name'] for step in with_key],
                         ['Check the traffic App configuration', 'Create the traffic App token'])
        # The configuration check sees only whether the key is set.
        self.assertEqual(with_key[0]['env']['HAS_KEY'],
                         "${{ secrets.TRAFFIC_APP_PRIVATE_KEY != '' }}")
        token_step = with_key[1]
        self.assertTrue(token_step['uses'].startswith('actions/create-github-app-token@'))
        self.assertEqual(token_step['with'], {
            'client-id': '${{ vars.TRAFFIC_APP_CLIENT_ID }}',
            'private-key': '${{ secrets.TRAFFIC_APP_PRIVATE_KEY }}',
            'permission-administration': 'read',
        })
        with_token = [step for step in steps if 'steps.app-token.outputs.token' in str(step)]
        self.assertEqual([step['name'] for step in with_token], ['Fetch traffic from the GitHub API'])
        self.assertNotRegex(with_token[0]['run'], r'\bpython|\.py\b|source/')
        alert = jobs['alert']
        self.assertNotIn('environment', alert)
        self.assertNotIn('secrets.', str(alert))

    @unittest.skipUnless((WORKFLOWS / 'traffic-history.yml').is_file(),
                         '.github/workflows/traffic-history.yml does not exist')
    def test_traffic_alert_reads_the_commit_its_collection_wrote(self):
        jobs = workflows()['traffic-history.yml']['jobs']
        collect, alert = jobs['collect'], jobs['alert']
        self.assertEqual(collect['outputs'], {'history-sha': '${{ steps.push.outputs.sha }}'})
        push = next(step for step in collect['steps'] if step.get('id') == 'push')
        # Both successful exits, pushed and nothing to commit, record the commit.
        self.assertIn('echo "sha=$(git rev-parse HEAD)" >> "$GITHUB_OUTPUT"', push['run'])
        self.assertEqual(push['run'].count('exit 0'), 1, 'only recorded() exits successfully')
        self.assertEqual(push['run'].count('recorded\n'), 2)
        self.assertEqual(alert['needs'], 'collect')
        history = [step for step in alert['steps']
                   if step.get('uses', '').startswith('actions/checkout@') and step['with'].get('path') == 'history']
        self.assertEqual(len(history), 1)
        self.assertEqual(history[0]['with']['ref'], '${{ needs.collect.outputs.history-sha }}')
        # An empty output must stop the job, not check out the default branch.
        guard = alert['steps'][alert['steps'].index(history[0]) - 1]
        self.assertEqual(guard['env'], {'HISTORY_SHA': '${{ needs.collect.outputs.history-sha }}'})
        self.assertIn('^[0-9a-f]{40}$', guard['run'])
        self.assertIn('exit 1', guard['run'])

    def test_milestone_workflow_never_runs_pull_request_code(self):
        document = workflows()['pr-milestones.yml']
        self.assertIn('github.event.pull_request.number', document['concurrency']['group'])
        self.assertEqual(set(document['on']), {'push', 'pull_request', 'schedule', 'workflow_dispatch'})
        self.assertEqual(document['on']['push'], {'paths': ['.github/workflows/pr-milestones.yml']})
        self.assertEqual(document['on']['pull_request'],
                         {'types': ['opened', 'reopened', 'edited', 'milestoned']})
        self.assertEqual(document['permissions'], {})
        job = document['jobs']['reconcile']
        self.assertEqual(job['permissions'], {'issues': 'read', 'pull-requests': 'write'})
        self.assertIn('github.event.repository.default_branch', job['if'])
        self.assertIn("github.event_name == 'schedule'", job['if'])
        self.assertEqual(len(job['steps']), 1)
        step = job['steps'][0]
        self.assertEqual(set(step), {'name', 'env', 'run'})
        self.assertEqual(step['env'], {'GH_TOKEN': '${{ github.token }}'})
        self.assertNotIn('${{', step['run'])

    def test_milestone_workflow_leaves_fork_pull_requests_to_the_scan(self):
        # Only a pull request whose head is in this repository is handled by its
        # event, and only by a job that holds a write token. The scan covers the rest.
        document = workflows()['pr-milestones.yml']
        same_repository = ("github.event_name == 'pull_request' && "
                           "github.event.pull_request.head.repo.full_name == github.repository")
        for job_id in ('reconcile', 'watch'):
            with self.subTest(job=job_id):
                condition = ' '.join(str(document['jobs'][job_id]['if']).split())
                self.assertIn(same_repository, condition)
                self.assertNotIn("github.event_name == 'pull_request' ||", condition)

    def test_milestone_workflow_starts_a_job_only_where_it_can_act(self):
        # A pull request event starts the removal only when its payload shows a
        # milestone, and the watch only when the pull request opens or reopens;
        # the scan, the push and a manual run keep both jobs unconditional.
        document = workflows()['pr-milestones.yml']
        reconcile = ' '.join(str(document['jobs']['reconcile']['if']).split())
        self.assertIn("github.repository && github.event.pull_request.milestone != null)",
                      reconcile)
        watch = ' '.join(str(document['jobs']['watch']['if']).split())
        self.assertIn("github.repository && (github.event.action == 'opened' || "
                      "github.event.action == 'reopened'))", watch)
        for condition in (reconcile, watch):
            with self.subTest(condition=condition):
                self.assertIn("github.ref == format('refs/heads/{0}', "
                              "github.event.repository.default_branch)", condition)
                self.assertEqual(condition.count('github.event.pull_request.milestone'),
                                 condition.count('milestone != null'))
        self.assertIn("github.event_name == 'schedule'", reconcile)

    def test_milestone_workflow_watches_the_scheduled_runs_with_a_read_token(self):
        document = workflows()['pr-milestones.yml']
        self.assertEqual(set(document['jobs']), {'reconcile', 'watch'})
        job = document['jobs']['watch']
        self.assertEqual(job['permissions'], {'actions': 'read'})
        self.assertIn("github.event_name != 'schedule'", job['if'])
        self.assertEqual(len(job['steps']), 1)
        step = job['steps'][0]
        self.assertEqual(set(step), {'name', 'env', 'run'})
        self.assertEqual(step['env'], {'GH_TOKEN': '${{ github.token }}'})
        self.assertNotIn('${{', step['run'])
        self.assertNotIn('uses', step)

    def test_milestone_workflow_has_no_checkout_and_no_secret(self):
        text = (WORKFLOWS / 'pr-milestones.yml').read_text(encoding='utf-8')
        self.assertNotIn('actions/checkout', text)
        self.assertNotIn('secrets.', text)

    def test_no_workflow_is_started_by_pull_request_target(self):
        # GitHub blocks the event by default in a public repository, so such a
        # workflow ends in startup_failure with no job and no message. A workflow
        # that needs no secret uses pull_request.
        for name, document in workflows().items():
            with self.subTest(workflow=name):
                self.assertNotIn('pull_request_target', document['on'])

    def test_closing_keywords_read_the_pull_request_from_the_event_file(self):
        document = workflows()['closing-keywords.yml']
        self.assertEqual(document['on'], {'pull_request': {
            'types': ['opened', 'synchronize', 'reopened', 'edited']}})
        self.assertIn('github.event.pull_request.number', document['concurrency']['group'])
        self.assertEqual(document['permissions'], {'contents': 'read'})
        self.assertEqual(list(document['jobs']), ['check'])
        job = document['jobs']['check']
        # Read-only. Every open pull request reports a result; a closed or merged
        # one is skipped, because an edit of its title or body would otherwise
        # fail on a head commit that a deleted branch no longer reaches.
        self.assertEqual(job['permissions'],
                         {'contents': 'read', 'issues': 'read', 'pull-requests': 'read'})
        self.assertEqual(job.get('if'), "github.event.pull_request.state == 'open'")
        checkout = next(step for step in job['steps']
                        if str(step.get('uses', '')).startswith('actions/checkout@'))
        self.assertEqual(checkout['with']['fetch-depth'], 0)
        step = next(step for step in job['steps']
                    if 'check_closing_keywords.py' in (step.get('run') or ''))
        self.assertEqual(step['env'], {'GITHUB_TOKEN': '${{ secrets.GITHUB_TOKEN }}'})
        self.assertNotIn('continue-on-error', step)
        # The title and body are untrusted: the tool reads them from the event file.
        self.assertNotIn('${{', step['run'])
        self.assertIn('--event "$GITHUB_EVENT_PATH"', step['run'])

    def test_settings_drift_checks_on_a_schedule_with_the_read_only_token(self):
        document = workflows()['settings-drift.yml']
        self.assertEqual(set(document['on']), {'schedule', 'workflow_dispatch'})
        crons = [entry['cron'] for entry in document['on']['schedule']]
        self.assertEqual(len(crons), 1)
        self.assertNotEqual(crons[0].split()[0], '0', 'schedule off the hour')
        # Contents read only: no administrator token, no secret and no write.
        self.assertEqual(document['permissions'], {'contents': 'read'})
        self.assertNotIn('secrets.', str(document))
        jobs = document['jobs']
        self.assertEqual(list(jobs), ['detect'])
        job = jobs['detect']
        self.assertEqual(job['permissions'], {'contents': 'read'})
        self.assertNotIn('if', job)
        steps = job['steps']
        step = next(step for step in steps if 'setup_repository.py' in (step.get('run') or ''))
        self.assertEqual(step['env']['GH_TOKEN'], '${{ github.token }}')
        self.assertNotIn('continue-on-error', step)
        for argument in ('python tools/setup_repository.py', '--repo "$GITHUB_REPOSITORY"', '--check',
                         '--token-scope workflow', '--summary "$GITHUB_STEP_SUMMARY"'):
            with self.subTest(argument=argument):
                self.assertIn(argument, step['run'])
        for option in ('--apply', '--report', '--evidence'):
            with self.subTest(option=option):
                self.assertNotIn(option, step['run'])
        setup = [i for i, s in enumerate(steps) if str(s.get('uses', '')).startswith('actions/setup-python@')]
        self.assertTrue(setup and setup[0] < steps.index(step), 'set up Python before the check')

    def test_scorecard_publishes_only_from_the_default_branch_of_a_public_repository(self):
        document = workflows()['scorecard.yml']
        self.assertEqual(set(document['on']),
                         {'branch_protection_rule', 'push', 'schedule', 'workflow_dispatch'})
        # A push to any other branch would start a run whose jobs all skip. The
        # filter names the default branch; codeql_default_branch() in
        # tools/check_repository.py fails while it names another.
        self.assertIsInstance(document['on']['push'], dict, 'push needs a branch filter')
        self.assertEqual(set(document['on']['push']), {'branches'})
        branches = document['on']['push']['branches']
        self.assertEqual(len(branches), 1, branches)
        self.assertNotIn('*', branches[0])
        self.assertIn('.github/workflows/scorecard.yml', check_repository.DEFAULT_BRANCH_WORKFLOWS)
        # Scheduled events carry no repository in their payload: the weekly
        # run must be exempt from the branch test, and the visibility is read
        # from the API in a job of its own.
        gate = document['jobs']['visibility']
        self.assertIn("github.event_name == 'schedule' ||", gate['if'])
        self.assertIn('github.ref_name == github.event.repository.default_branch', gate['if'])
        self.assertNotIn('github.event.repository.private', str(document))
        self.assertIn('.visibility', gate['steps'][0]['run'])
        self.assertEqual(gate['permissions'], {'contents': 'read'})
        job = document['jobs']['analysis']
        self.assertEqual(job['needs'], 'visibility')
        self.assertEqual(job['if'], "needs.visibility.outputs.public == 'true'")
        # The Scorecard service accepts published results only from a job made
        # of approved actions, with no run steps.
        self.assertTrue(all('uses' in step and 'run' not in step for step in job['steps']))
        self.assertEqual([step['uses'].split('@')[0] for step in job['steps']],
                         ['actions/checkout', 'ossf/scorecard-action', 'actions/upload-artifact',
                          'github/codeql-action/upload-sarif'])
        self.assertIs(job['steps'][1]['with']['publish_results'], True)

    def test_code_scanning_covers_each_language_and_skips_when_unavailable(self):
        document = workflows()['codeql.yml']
        triggers = document['on']
        self.assertEqual(set(triggers), {'push', 'pull_request', 'schedule', 'workflow_dispatch'})
        # The default branch is listed by name and may be renamed; Repository
        # integrity checks that it is present (see the next test). Pushes are
        # analyzed on the default branch only, not on the release branches.
        self.assertEqual(set(triggers['push']), {'branches'})
        branches = triggers['push']['branches']
        self.assertEqual(len(branches), 1, branches)
        self.assertNotIn('*', branches[0])
        self.assertNotIn('release/**', branches)
        # Pull requests into the default and release branches are analyzed,
        # unless they change only Markdown files and files under docs/.
        self.assertEqual(set(triggers['pull_request']), {'branches', 'paths-ignore'})
        self.assertEqual(triggers['pull_request']['branches'], [branches[0], 'release/**'])
        self.assertEqual(triggers['pull_request']['paths-ignore'], ['**/*.md', 'docs/**'])
        jobs = document['jobs']
        gate = jobs['availability']['steps'][0]
        self.assertIn('.visibility', gate['run'])
        self.assertEqual(gate['env']['CODE_SCANNING'], '${{ vars.CODE_SCANNING }}')
        expected = {
            'analyze': ("needs.availability.outputs.enabled == 'true' && "
                        "github.event_name != 'pull_request'",
                        ['actions/checkout', 'github/codeql-action/init',
                         'github/codeql-action/analyze']),
            'analyze-pr': ("needs.availability.outputs.enabled == 'true' && "
                           "github.event_name == 'pull_request' && "
                           "needs.availability.outputs.languages != '[]'",
                           ['actions/checkout', 'github/codeql-action/init',
                            'github/codeql-action/analyze', 'actions/upload-artifact']),
        }
        # Pushes, the schedule and manual runs analyze every language; a pull
        # request analyzes the languages the chooser lists.
        self.assertEqual(sorted(jobs['analyze']['strategy']['matrix']['language']),
                         ['actions', 'javascript-typescript', 'python'])
        self.assertEqual(jobs['analyze-pr']['strategy']['matrix']['language'],
                         '${{ fromJSON(needs.availability.outputs.languages) }}')
        for job_id, (condition, sequence) in expected.items():
            with self.subTest(job=job_id):
                job = jobs[job_id]
                self.assertEqual(job['needs'], 'availability')
                self.assertEqual(job['if'], condition)
                steps = [step for step in job['steps'] if 'uses' in step]
                self.assertEqual([step['uses'].split('@')[0] for step in steps], sequence)
                self.assertEqual(steps[1]['with']['queries'], 'security-extended')
        # Pull request analysis writes nothing to code scanning.
        self.assertEqual(jobs['analyze-pr']['permissions'], {'contents': 'read'})
        pr_analyze = jobs['analyze-pr']['steps'][2]['with']
        self.assertEqual(pr_analyze['upload'], 'never')
        self.assertIs(pr_analyze['upload-database'], False)
        artifact = jobs['analyze-pr']['steps'][3]['with']
        self.assertEqual(artifact['path'], pr_analyze['output'])
        self.assertEqual(artifact['if-no-files-found'], 'error')

    def test_code_scanning_chooses_pull_request_languages_from_the_base_commit(self):
        job = workflows()['codeql.yml']['jobs']['availability']
        self.assertEqual(job['permissions'], {'contents': 'read', 'pull-requests': 'read'})
        self.assertEqual(job['outputs']['languages'], '${{ steps.languages.outputs.languages }}')
        steps = {step.get('name'): step for step in job['steps']}
        checkout = steps['Check out the language chooser of the base commit']
        # The base commit's chooser: a pull request cannot change its own choice.
        self.assertEqual(checkout['with']['ref'], '${{ github.event.pull_request.base.sha }}')
        self.assertIs(checkout['with']['persist-credentials'], False)
        self.assertEqual(checkout['with']['sparse-checkout'], 'tools/codeql_languages.py')
        self.assertEqual(checkout['if'],
                         "steps.check.outputs.enabled == 'true' && "
                         "github.event_name == 'pull_request'")
        choose = steps['Choose the languages']
        self.assertEqual(choose['if'], "steps.check.outputs.enabled == 'true'")
        self.assertNotIn('${{', choose['run'])
        self.assertIn('--summary "$GITHUB_STEP_SUMMARY"', choose['run'])

    @unittest.skipUnless(shutil.which('bash') and shutil.which('jq'), 'needs bash and jq')
    def test_code_scanning_analyzes_every_language_unless_the_chooser_is_certain(self):
        run = next(step for step in workflows()['codeql.yml']['jobs']['availability']['steps']
                   if step.get('name') == 'Choose the languages')['run']
        every = ['actions', 'javascript-typescript', 'python']

        def chosen(event, stdout='', status=0):
            """The languages output of the step, with python3 replaced by a stub."""
            with tempfile.TemporaryDirectory() as folder:
                stub = Path(folder, 'python3')
                stub.write_text(f"#!/bin/sh\nprintf '%s' '{stdout}'\nexit {status}\n",
                                encoding='utf-8')
                stub.chmod(0o755)
                output = Path(folder, 'output')
                environment = {**os.environ, 'PATH': f"{folder}{os.pathsep}{os.environ['PATH']}",
                               'EVENT_NAME': event, 'GITHUB_OUTPUT': str(output),
                               'GITHUB_EVENT_PATH': 'event.json', 'GITHUB_REPOSITORY': 'o/n',
                               'GITHUB_STEP_SUMMARY': str(Path(folder, 'summary'))}
                subprocess.run(['bash', '-e', '-o', 'pipefail', '-c', run], env=environment,
                               check=True, capture_output=True, text=True)
                line, = output.read_text(encoding='utf-8').splitlines()
                return json.loads(line.removeprefix('languages='))
        self.assertEqual(chosen('push'), every)
        self.assertEqual(chosen('schedule', stdout='["python"]'), every)
        self.assertEqual(chosen('pull_request', stdout='["python"]'), ['python'])
        self.assertEqual(chosen('pull_request', stdout='["actions", "python"]'),
                         ['actions', 'python'])
        self.assertEqual(chosen('pull_request', stdout='[]'), [])
        # A chooser that fails or is missing, or prints anything but a list of
        # known languages, analyzes every language.
        self.assertEqual(chosen('pull_request', stdout='["python"]', status=1), every)
        self.assertEqual(chosen('pull_request', status=2), every)
        for stdout in ('', 'python', '["python", "rust"]', '{"python": 1}', '[1]'):
            with self.subTest(stdout=stdout):
                self.assertEqual(chosen('pull_request', stdout=stdout), every)

    def test_integrity_verifies_the_candidate_before_any_check(self):
        name, job_id = REQUIRED_JOB
        steps = workflows()[name]['jobs'][job_id]['steps']
        names = [step.get('name') for step in steps]
        step = steps[names.index('Verify the candidate')]
        # Straight after the checkout: no tool installed and no check run yet.
        self.assertEqual(names.index('Verify the candidate'),
                         names.index('Check out candidate') + 1)
        self.assertEqual(step['env'], {
            'CANDIDATE_SHA': '${{ github.sha }}',
            'EVENT_NAME': '${{ github.event_name }}',
            'PR_HEAD_SHA': '${{ github.event.pull_request.head.sha }}'})
        for text in ('git rev-parse HEAD', '"$CANDIDATE_SHA"', "'HEAD^2'", '"$PR_HEAD_SHA"',
                     'pull_request', 'exit 1'):
            self.assertIn(text, step['run'])
        # The run names both SHAs and the report carries the same comparison.
        self.assertIn('the event names $CANDIDATE_SHA', step['run'])
        run = next(step for step in steps if step.get('name') == 'Run the repository checks')
        for argument in ('--candidate-sha "$GITHUB_SHA"', '--candidate-event "$GITHUB_EVENT_NAME"'):
            self.assertIn(argument, run['run'])

    def test_integrity_runs_every_check_with_its_context(self):
        name, job_id = REQUIRED_JOB
        steps = workflows()[name]['jobs'][job_id]['steps']
        step = next(step for step in steps if step.get('name') == 'Run the repository checks')
        self.assertEqual(step['env'], {
            'IS_TEMPLATE': '${{ github.event.repository.is_template }}',
            'DEFAULT_BRANCH': '${{ github.event.repository.default_branch }}',
            'PR_HEAD_SHA': '${{ github.event.pull_request.head.sha }}'})
        # The default branch lets the run check that CodeQL covers it.
        # --ci fails a working tree that an earlier step or a check changed.
        for argument in ('tools/check_repository.py --strict', '--ci',
                         '--repository "$GITHUB_REPOSITORY"',
                         '--default-branch "$DEFAULT_BRANCH"', '--template "$IS_TEMPLATE"',
                         '--summary "$GITHUB_STEP_SUMMARY"'):
            self.assertIn(argument, step['run'])
        # The parser, the quality tools and actionlint are installed by earlier steps.
        position = steps.index(step)
        for earlier in ('Install pinned configuration parser',
                        'Install hash-locked Python quality tools',
                        'Install checksum-verified actionlint'):
            with self.subTest(step=earlier):
                self.assertLess(next(i for i, s in enumerate(steps) if s.get('name') == earlier),
                                position)
        # The reports are kept whatever the outcome.
        upload = steps[position + 1]
        self.assertTrue(upload['uses'].startswith('actions/upload-artifact@'))
        self.assertEqual(upload['if'], 'always()')
        self.assertEqual(upload['with']['path'], 'test-results/integrity/')
        self.assertEqual(upload['with']['if-no-files-found'], 'error')
        self.assertLessEqual(int(upload['with']['retention-days']), 30)
        self.assertIn('${{ github.sha }}', upload['with']['name'])

    def test_every_artifact_keeps_its_documented_retention(self):
        present = set(workflows())
        uploads = {}
        for name, document in workflows().items():
            for job in document['jobs'].values():
                for step in job.get('steps', []):
                    if str(step.get('uses', '')).startswith('actions/upload-artifact@'):
                        prefix = step['with']['name'].split('${{')[0]
                        uploads[(name, prefix)] = step['with'].get('retention-days')
        expected = {key: days for key, days in ARTIFACT_RETENTION.items() if key[0] in present}
        # Every upload sets its retention explicitly, as listed.
        self.assertEqual(uploads, expected)
        guide = (ROOT / CI_USAGE_GUIDE).read_text(encoding='utf-8')
        section = guide.split('## 📦 Caches and artifact retention', 1)[1].split('\n## ', 1)[0]
        for _, prefix in ARTIFACT_RETENTION:
            with self.subTest(artifact=prefix):
                self.assertIn(f'| `{prefix}*` |', section)
        self.assertEqual(set(ARTIFACT_RETENTION.values()), {30})
        self.assertIn('Every artifact is kept 30 days.', section)

    def test_no_setup_step_turns_on_a_dependency_cache(self):
        # The measured saving is under a second
        # (docs/repo_governance/CI_USAGE.md#-caches-and-artifact-retention).
        setups = 0
        for name, document in workflows().items():
            for job_id, job in document['jobs'].items():
                for step in job.get('steps', []):
                    uses = str(step.get('uses', ''))
                    settings = step.get('with') or {}
                    with self.subTest(workflow=name, job=job_id, step=step.get('name')):
                        if uses.startswith('actions/setup-python@'):
                            setups += 1
                            self.assertNotIn('cache', settings)
                        elif uses.startswith('actions/setup-node@'):
                            setups += 1
                            self.assertIs(settings.get('package-manager-cache'), False)
                            self.assertNotIn('cache', settings)
                        self.assertFalse(uses.startswith('actions/cache'), uses)
        self.assertGreater(setups, 0)

    def test_every_pip_install_is_hash_locked(self):
        installs = 0
        for name, document in workflows().items():
            for job_id, job in document['jobs'].items():
                for step in job.get('steps', []):
                    run = step.get('run') or ''
                    if 'pip install' not in run:
                        continue
                    installs += 1
                    with self.subTest(workflow=name, job=job_id, step=step.get('name')):
                        self.assertIn('--require-hashes', run)
                        self.assertIn('--only-binary=:all:', run)
                        self.assertRegex(run, r'-r \S+requirements[\w.-]*\.txt')
        self.assertGreater(installs, 0)
        for path in ('.github/requirements.txt', 'tools/requirements-quality-ci.txt'):
            text = (ROOT / path).read_text(encoding='utf-8')
            for requirement in re.split(r'\n(?=\S)', re.sub(r'(?m)^#.*\n?', '', text).strip()):
                with self.subTest(file=path, requirement=requirement.split()[0]):
                    self.assertRegex(requirement.split()[0], r'^[\w.-]+==[\w.]+$')
                    self.assertRegex(requirement, r'--hash=sha256:[0-9a-f]{64}')

    def test_jobs_that_run_node_set_it_up_first(self):
        # The repository tests and the issue checker run the label scripts too.
        uses_node = re.compile(r'\bnode\s|unittest|check_issues\.py|check_repository\.py')
        versions, jobs = set(), 0
        for name, document in workflows().items():
            for job_id, job in document['jobs'].items():
                steps = job.get('steps', [])
                runs = [i for i, step in enumerate(steps) if uses_node.search(step.get('run') or '')]
                if not runs:
                    continue
                jobs += 1
                setups = [i for i, step in enumerate(steps)
                          if str(step.get('uses', '')).startswith('actions/setup-node@')]
                with self.subTest(workflow=name, job=job_id):
                    self.assertTrue(setups and setups[0] < runs[0], 'set up Node.js before using it')
                    versions.add(str(steps[setups[0]]['with']['node-version']))
        self.assertGreater(jobs, 0)
        self.assertEqual(len(versions), 1, f'one Node.js version everywhere, found {versions}')

    def test_toolchain_versions_are_exact_and_shared(self):
        # Floating versions let a new patch release change CI without a commit.
        exact = re.compile(r'^\d+\.\d+\.\d+$')
        minimum_job = MINIMUM_JOB
        floor = re.search(r'^python_version = "(\d+\.\d+)"$',
                          (ROOT / 'pyproject.toml').read_text(encoding='utf-8'), re.M)
        assert floor, 'pyproject.toml sets no python_version'
        minimum = floor.group(1)
        python, node = set(), set()
        for name, document in workflows().items():
            for job_id, job in document['jobs'].items():
                for step in job.get('steps', []):
                    uses, settings = str(step.get('uses', '')), step.get('with') or {}
                    with self.subTest(workflow=name, job=job_id, uses=uses):
                        if uses.startswith('actions/setup-python@'):
                            version = str(settings['python-version'])
                            self.assertRegex(version, exact)
                            if (name, job_id) == minimum_job:
                                self.assertTrue(version.startswith(minimum + '.'),
                                                f'the minimum-version job runs {minimum}.x')
                            else:
                                python.add(version)
                        if uses.startswith('actions/setup-node@'):
                            self.assertRegex(str(settings['node-version']), exact)
                            self.assertIs(settings.get('package-manager-cache'), False)
                            node.add(str(settings['node-version']))
        self.assertEqual(len(python), 1, f'one Python version outside the minimum job, found {python}')
        self.assertEqual(len(node), 1, f'one Node.js version everywhere, found {node}')

    def test_minimum_python_runs_apart_from_the_required_check(self):
        documents = workflows()
        # Repository integrity holds the required job alone.
        self.assertEqual(list(documents[REQUIRED_JOB[0]]['jobs']), [REQUIRED_JOB[1]])
        name, job_id = MINIMUM_JOB
        document = documents[name]
        triggers = document['on']
        self.assertEqual(set(triggers), {'pull_request', 'push', 'workflow_dispatch'})
        # Only a pull request that changes what Python runs, or its requirements.
        self.assertEqual(triggers['pull_request'], {'paths': [
            '**/*.py', 'tests/**', 'tools/**', '.github/scripts/**', 'pyproject.toml',
            '.github/requirements.txt', '.github/workflows/minimum-python.yml']})
        # Pushes to the default branch only, listed by name; Repository integrity
        # checks that it is present.
        self.assertEqual(set(triggers['push']), {'branches'})
        branches = triggers['push']['branches']
        self.assertEqual(len(branches), 1, branches)
        self.assertNotIn('*', branches[0])
        self.assertEqual(document['permissions'], {'contents': 'read'})
        self.assertEqual(list(document['jobs']), [job_id])
        job = document['jobs'][job_id]
        self.assertEqual(job['name'], 'Minimum Python (3.11)')
        self.assertNotEqual(job['name'], REQUIRED_CHECK)
        self.assertNotIn('if', job)
        # The runner allowlist may route it, and a job that may run
        # self-hosted lists its permissions: the workflow's, no more.
        self.assertIn(job.get('permissions'), (None, {'contents': 'read'}))
        self.assertEqual(job['timeout-minutes'], 5)
        self.assertEqual(job['steps'][-1]['run'], 'python -m unittest discover -s tests')
        concurrency = document['concurrency']
        self.assertIn('github.event.pull_request.number', concurrency['group'])
        self.assertIn('github.run_id', concurrency['group'])
        self.assertEqual(concurrency['cancel-in-progress'],
                         "${{ github.event_name == 'pull_request' }}")

    def test_dependabot_covers_each_pinned_dependency_once(self):
        document = strict_yaml.load((ROOT / '.github/dependabot.yml').read_text(encoding='utf-8'))
        self.assertEqual(document['version'], 2)
        updates = document['updates']
        # One block per ecosystem: a week with updates in both pip directories
        # still opens a single pull request.
        self.assertEqual(sorted(u['package-ecosystem'] for u in updates), ['github-actions', 'pip'])
        covered = sorted(directory for u in updates
                         for directory in u.get('directories', [u.get('directory')]))
        self.assertEqual(covered, ['/', '/.github', '/tools'])
        # Every tracked requirements file sits in a directory a pip block covers.
        tracked = subprocess.run(['git', 'ls-files', '*requirements*.txt'], cwd=ROOT, check=True,
                                 capture_output=True, text=True).stdout.split()
        self.assertTrue(tracked, 'no tracked requirements file found')
        for name in tracked:
            self.assertIn('/' + str(Path(name).parent), covered, name)
        for update in updates:
            with self.subTest(ecosystem=update['package-ecosystem']):
                self.assertNotIn('milestone', update)
                self.assertEqual([label for label in update['labels'] if label in {'P1', 'P2', 'P3'}], ['P3'])
                # One weekly pull request per ecosystem, at a stated local time.
                schedule = update['schedule']
                self.assertEqual(schedule['interval'], 'weekly')
                self.assertTrue({'day', 'time', 'timezone'} <= set(schedule), schedule)
                self.assertIsInstance(update.get('open-pull-requests-limit'), int)
                self.assertTrue(update.get('commit-message', {}).get('prefix'))
                # A version update waits at least 14 days after its release, so a
                # package that is withdrawn within days is never proposed.
                self.assertGreaterEqual(update.get('cooldown', {}).get('default-days', 0), 14)
                # A catch-all group keeps related pins, such as CodeQL's init
                # and analyze steps, in a single pull request.
                self.assertTrue(any('*' in group.get('patterns', [])
                                    for group in (update.get('groups') or {}).values()),
                                'needs a group with pattern "*"')

    def test_codeql_action_steps_share_one_pin(self):
        pins = {step['uses'].split('@', 1)[1]
                for document in workflows().values()
                for job in document['jobs'].values()
                for step in job.get('steps', [])
                if str(step.get('uses', '')).startswith('github/codeql-action/')}
        self.assertTrue(pins, 'no github/codeql-action steps found')
        self.assertEqual(len(pins), 1, f'CodeQL action steps use different pins: {pins}')


def milestone_script(job='reconcile'):
    run = workflows()['pr-milestones.yml']['jobs'][job]['steps'][0]['run']
    return run.split("<<'PY'\n", 1)[1].rsplit('PY', 1)[0]


DENIED = 'Resource not accessible by integration'


def http_error(code, body, headers=None):
    message = Message()
    for name, value in (headers or {}).items():
        message[name] = value
    return HTTPError('https://api.github.com/repos/o/r/issues/6', code, 'refused', message,
                     io.BytesIO(json.dumps({'message': body}).encode()))


class FakeGitHub:
    def __init__(self, pulls, issues=(), *, read_only=False, sticky=False, unpersisted=False,
                 refuse=None, refuse_reads=False):
        self.items = {pull['number']: dict(pull, pull_request={}) for pull in pulls}
        self.items.update({issue['number']: dict(issue) for issue in issues})
        self.patches = []
        self.requests = []
        # Every PATCH is refused: with the 403 of a read-only token, or with the
        # given (status, message, headers).
        self.refuse: tuple[int, str, dict[str, str]] | None = refuse or ((403, DENIED, {}) if read_only else None)
        self.sticky = sticky  # a PATCH succeeds but the milestone stays
        # A PATCH whose response reports the change, which a later read does not show.
        self.unpersisted = unpersisted
        # The refusal applies to reads too, as a rate limit does.
        self.refuse_reads = refuse_reads

    def __call__(self, method, path, data=None):
        self.requests.append((method, path))
        if self.refuse and self.refuse_reads:
            raise http_error(self.refuse[0], self.refuse[1], self.refuse[2])
        if path.startswith('/repos/o/r/pulls?'):
            match = re.search(r'[?&]page=(\d+)', path)
            assert match, path
            page = int(match.group(1))
            pulls = [item for item in self.items.values() if 'pull_request' in item]
            return pulls[(page - 1) * 100:page * 100]
        number = int(path.rsplit('/', 1)[1])
        if method == 'PATCH':
            if self.refuse:
                raise http_error(self.refuse[0], self.refuse[1], self.refuse[2])
            self.patches.append(number)
            if self.unpersisted:
                return dict(self.items[number], milestone=data['milestone'])
            if not self.sticky:
                self.items[number]['milestone'] = data['milestone']
        return dict(self.items[number])


@unittest.skipIf(yaml is None and not os.environ.get('GITHUB_ACTIONS'),
                 'PyYAML is not installed: python -m pip install -r .github/requirements.txt')
class MilestoneScriptTests(unittest.TestCase):
    def script(self):
        namespace = {'__name__': 'milestones'}
        exec(milestone_script(), namespace)  # trusted: the script under test, from this repository
        return namespace

    def reconcile(self):
        """The script's reconcile, with the line it prints for each pull request
        captured, so that the test log stays readable."""
        reconcile = self.script()['reconcile']

        def quiet(*args):
            with contextlib.redirect_stdout(io.StringIO()):
                return reconcile(*args)
        return quiet

    def run_job(self, api, event, actor='someone'):
        """Run the job's logic; return the job summary and what it printed."""
        published: list[str] = []
        with unittest.mock.patch('sys.stdout', new_callable=io.StringIO) as out:
            self.script()['run'](api, 'o/r', event, published.append, actor)
        return ''.join(published), out.getvalue()

    def test_pull_request_event_clears_only_that_pull_request(self):
        api = FakeGitHub([{'number': 1, 'milestone': {'title': 'v1'}},
                          {'number': 2, 'milestone': {'title': 'v1'}}])
        self.reconcile()(api, 'o/r', {'number': 1, 'pull_request': {}})
        self.assertEqual(api.patches, [1])
        self.assertIsNotNone(api.items[2]['milestone'])

    def test_scan_clears_every_pull_request_and_never_touches_issues(self):
        pulls = [{'number': n, 'milestone': {'title': 'v1'} if n % 2 else None} for n in range(1, 151)]
        api = FakeGitHub(pulls, issues=[{'number': 500, 'milestone': {'title': 'v1'}}])
        self.reconcile()(api, 'o/r', {'schedule': '17 3 * * *'})
        self.assertEqual(api.patches, list(range(1, 151, 2)))
        self.assertIsNotNone(api.items[500]['milestone'])

    def test_an_issue_number_is_refused(self):
        api = FakeGitHub([], issues=[{'number': 7, 'milestone': {'title': 'v1'}}])
        with self.assertRaisesRegex(ValueError, 'Refusing to change an issue'):
            self.reconcile()(api, 'o/r', {'number': 7, 'pull_request': {}})
        self.assertEqual(api.patches, [])

    def test_a_pull_request_without_a_milestone_is_left_alone(self):
        api = FakeGitHub([{'number': 3, 'milestone': None}])
        self.assertEqual(self.reconcile()(api, 'o/r', {'number': 3, 'pull_request': {}}), [])
        self.assertEqual(api.patches, [])

    def test_a_milestone_that_survives_the_change_fails(self):
        api = FakeGitHub([{'number': 4, 'milestone': {'title': 'v1'}}], sticky=True)
        with self.assertRaisesRegex(ValueError, 'PR #4 still has a milestone'):
            self.reconcile()(api, 'o/r', {'number': 4, 'pull_request': {}})

    def test_a_removal_is_read_back_after_the_change(self):
        api = FakeGitHub([{'number': 8, 'milestone': {'title': 'v1'}}])
        self.assertEqual(self.reconcile()(api, 'o/r', {'number': 8, 'pull_request': {}}), [(8, 'v1')])
        self.assertEqual(api.requests, [('GET', '/repos/o/r/issues/8'), ('PATCH', '/repos/o/r/issues/8'),
                                        ('GET', '/repos/o/r/issues/8')])

    def test_a_change_the_response_reports_but_github_does_not_keep_fails(self):
        api = FakeGitHub([{'number': 9, 'milestone': {'title': 'v1'}}], unpersisted=True)
        published: list[str] = []
        with self.assertRaisesRegex(ValueError, 'PR #9 still has a milestone after the change'):
            self.script()['run'](api, 'o/r', {'number': 9, 'pull_request': {}}, published.append)
        self.assertEqual(published, [], 'no removal may be recorded')

    def test_the_summary_lists_each_removal_with_its_scope(self):
        api = FakeGitHub([{'number': 1, 'milestone': {'title': 'v1 | first\nrelease'}},
                          {'number': 2, 'milestone': None},
                          {'number': 3, 'milestone': {'title': 'v2'}}])
        summary, printed = self.run_job(api, {'schedule': '17 3 * * *'})
        self.assertEqual(api.patches, [1, 3])
        self.assertIn('Scope: every pull request.', summary)
        self.assertIn('| #1 | v1 \\| first release |', summary)
        self.assertIn('| #3 | v2 |', summary)
        self.assertIn('Removed 2 pull request milestone(s); scope: every pull request', printed)

    def test_a_run_with_nothing_to_remove_says_so(self):
        summary, _ = self.run_job(FakeGitHub([{'number': 5, 'milestone': None}]),
                                  {'number': 5, 'pull_request': {}})
        self.assertIn('Scope: pull request #5.', summary)
        self.assertIn('nothing was removed', summary)

    # The pull request events below are the payload parts the script reads.
    def fork_event(self, number=6):
        return {'number': number, 'pull_request': {'head': {'repo': {'full_name': 'fork/r'}}},
                'sender': {'login': 'someone'}}

    def bot_event(self, number=6):
        return {'number': number, 'pull_request': {'head': {'repo': {'full_name': 'o/r'}}},
                'sender': {'login': 'dependabot[bot]'}}

    def own_event(self, number=6):
        return {'number': number, 'pull_request': {'head': {'repo': {'full_name': 'o/r'}}},
                'sender': {'login': 'someone'}}

    def test_a_fork_pull_request_is_left_to_the_daily_scan(self):
        api = FakeGitHub([{'number': 6, 'milestone': {'title': 'v1'}}], read_only=True)
        summary, printed = self.run_job(api, self.fork_event())
        self.assertIn('::notice title=Milestone left to the daily scan::', printed)
        self.assertNotIn('::error', printed)
        self.assertIn('HTTP 403', summary)
        self.assertIn('daily scan or a manual run', summary)
        self.assertIsNotNone(api.items[6]['milestone'])

    def test_a_dependabot_pull_request_is_left_to_the_daily_scan(self):
        api = FakeGitHub([{'number': 6, 'milestone': {'title': 'v1'}}], read_only=True)
        summary, printed = self.run_job(api, self.bot_event())
        self.assertIn('::notice title=Milestone left to the daily scan::', printed)
        self.assertIn('daily scan or a manual run', summary)
        self.assertIn(DENIED, summary, 'the answer is recorded, since its wording is not matched')

    def test_a_run_whose_actor_is_dependabot_is_left_to_the_daily_scan(self):
        # GitHub decides the token by the run's actor; the sender can be someone else.
        api = FakeGitHub([{'number': 6, 'milestone': {'title': 'v1'}}], read_only=True)
        summary, printed = self.run_job(api, self.own_event(), actor='dependabot[bot]')
        self.assertIn('::notice title=Milestone left to the daily scan::', printed)
        self.assertNotIn('::error', printed)
        self.assertIsNotNone(api.items[6]['milestone'])

    def test_a_dependabot_run_with_a_writable_token_removes_the_milestone(self):
        # The event predicts a read-only token, but the job still tries the change.
        for event, actor in ((self.bot_event(), 'dependabot[bot]'), (self.own_event(), 'dependabot[bot]')):
            with self.subTest(event=event):
                api = FakeGitHub([{'number': 6, 'milestone': {'title': 'v1'}}])
                summary, printed = self.run_job(api, event, actor)
                self.assertEqual(api.patches, [6])
                self.assertIsNone(api.items[6]['milestone'])
                self.assertIn('| #6 | v1 |', summary)
                self.assertNotIn('::notice', printed)

    def test_a_changed_refusal_message_on_a_read_only_run_is_still_deferred(self):
        # No phrase of GitHub's answer is matched: a new wording must not fail the job.
        for message in ('Resource not accessible by GitHub Actions', 'Forbidden', 'Must have admin rights'):
            for event in (self.fork_event(), self.bot_event()):
                with self.subTest(message=message, event=event):
                    api = FakeGitHub([{'number': 6, 'milestone': {'title': 'v1'}}], refuse=(403, message, {}))
                    summary, printed = self.run_job(api, event)
                    self.assertIn('::notice title=Milestone left to the daily scan::', printed)
                    self.assertIn(f'HTTP 403: {{"message": "{message}"}}', summary)
                    self.assertIsNotNone(api.items[6]['milestone'])

    def test_the_same_refusal_on_a_pull_request_of_the_repository_fails(self):
        # A write token was expected: a changed policy or permission, not a fork.
        api = FakeGitHub([{'number': 6, 'milestone': {'title': 'v1'}}], read_only=True)
        published: list[str] = []
        with unittest.mock.patch('sys.stdout', new_callable=io.StringIO) as out:
            with self.assertRaises(HTTPError):
                self.script()['run'](api, 'o/r', self.own_event(), published.append)
        self.assertIn('::error title=Milestone change failed (authorization failure)::', out.getvalue())
        self.assertIn(DENIED, out.getvalue())
        self.assertEqual(published, [], 'a failure is never published as a deferral')

    def test_a_refusal_other_than_a_403_on_a_read_only_run_fails(self):
        # Only a 403 is expected, and only on a run that the event predicts as read-only.
        refusals: list[tuple[int, str, dict[str, str]]] = [
            (401, 'Bad credentials', {}), (404, 'Not Found', {}), (500, 'Server Error', {})]
        for refuse in refusals:
            for event in (self.fork_event(), self.bot_event()):
                with self.subTest(refuse=refuse, event=event):
                    api = FakeGitHub([{'number': 6, 'milestone': {'title': 'v1'}}], refuse=refuse)
                    with self.assertRaises(HTTPError):
                        self.run_job(api, event)

    def test_a_changed_refusal_message_on_a_pull_request_of_the_repository_fails(self):
        api = FakeGitHub([{'number': 6, 'milestone': {'title': 'v1'}}], refuse=(403, 'Forbidden', {}))
        with self.assertRaises(HTTPError):
            self.run_job(api, self.own_event())

    def test_the_denial_is_expected_only_for_a_403(self):
        api = FakeGitHub([{'number': 6, 'milestone': {'title': 'v1'}}], refuse=(401, DENIED, {}))
        with self.assertRaises(HTTPError):
            self.run_job(api, self.fork_event())

    def test_a_rate_limit_is_told_from_an_authorization_failure(self):
        for refuse, kind in (((403, 'API rate limit exceeded for installation', {}), 'rate limit'),
                             ((403, 'Forbidden', {'X-RateLimit-Remaining': '0'}), 'rate limit'),
                             ((429, 'Too many requests', {}), 'rate limit'),
                             ((403, 'Forbidden', {}), 'authorization failure'),
                             ((500, 'Server Error', {}), 'request failure')):
            with self.subTest(refuse=refuse):
                api = FakeGitHub([{'number': 6, 'milestone': {'title': 'v1'}}], refuse=refuse)
                with unittest.mock.patch('sys.stdout', new_callable=io.StringIO) as out:
                    with self.assertRaises(HTTPError):
                        self.script()['run'](api, 'o/r', self.own_event(), lambda text: None)
                self.assertIn(f'Milestone change failed ({kind})', out.getvalue())

    def test_a_rate_limit_on_a_read_only_run_is_not_a_deferral(self):
        for refuse in ((403, 'API rate limit exceeded', {}), (403, 'Forbidden', {'X-RateLimit-Remaining': '0'}),
                       (429, 'Too many requests', {})):
            for event in (self.fork_event(), self.bot_event()):
                with self.subTest(refuse=refuse, event=event):
                    api = FakeGitHub([{'number': 6, 'milestone': {'title': 'v1'}}], refuse=refuse)
                    with unittest.mock.patch('sys.stdout', new_callable=io.StringIO) as out:
                        with self.assertRaises(HTTPError):
                            self.script()['run'](api, 'o/r', event, lambda text: None)
                    self.assertIn('Milestone change failed (rate limit)', out.getvalue())

    def test_the_failure_annotation_is_one_line(self):
        api = FakeGitHub([{'number': 6, 'milestone': {'title': 'v1'}}],
                         refuse=(500, 'first\n::set-output name=x::y', {}))
        with unittest.mock.patch('sys.stdout', new_callable=io.StringIO) as out:
            with self.assertRaises(HTTPError):
                self.script()['run'](api, 'o/r', self.own_event(), lambda text: None)
        lines = out.getvalue().splitlines()
        self.assertEqual(len(lines), 1, lines)
        self.assertTrue(lines[0].startswith('::error '), lines)

    def test_an_error_body_that_cannot_be_read_still_fails_with_the_status(self):
        api = FakeGitHub([{'number': 6, 'milestone': {'title': 'v1'}}])

        def broken(method, path, data=None):
            if method == 'PATCH':
                raise HTTPError(path, 403, 'refused', Message(), None)
            return api(method, path, data)
        with unittest.mock.patch('sys.stdout', new_callable=io.StringIO) as out:
            with self.assertRaises(HTTPError):
                self.script()['run'](broken, 'o/r', self.own_event(), lambda text: None)
        self.assertIn('HTTP 403', out.getvalue())

    def test_a_read_only_token_fails_a_scan(self):
        api = FakeGitHub([{'number': 6, 'milestone': {'title': 'v1'}}], read_only=True)
        events: list[dict[str, object]] = [{'schedule': '17 3 * * *'}, {'inputs': {}}]
        for event in events:
            with self.subTest(event=event):
                with self.assertRaises(HTTPError):
                    self.run_job(api, event)

    def test_a_scan_covers_closed_and_merged_pull_requests_and_is_idempotent(self):
        pulls = [{'number': 1, 'state': 'open', 'milestone': {'title': 'v1'}},
                 {'number': 2, 'state': 'closed', 'milestone': {'title': 'v1'}},
                 {'number': 3, 'state': 'closed', 'merged_at': '2026-01-01T00:00:00Z',
                  'milestone': {'title': 'v2'}},
                 {'number': 4, 'state': 'open', 'milestone': None}]
        api = FakeGitHub(pulls)
        summary, _ = self.run_job(api, {'schedule': '17 3 * * *'})
        self.assertEqual(api.patches, [1, 2, 3])
        self.assertIn('| #3 | v2 |', summary)
        self.assertTrue(any('state=all' in path for _, path in api.requests))
        again, _ = self.run_job(api, {'schedule': '17 3 * * *'})
        self.assertEqual(api.patches, [1, 2, 3], 'a second scan changes nothing')
        self.assertIn('nothing was removed', again)

    def test_a_scan_reads_every_page(self):
        pulls: list[dict[str, object]] = [{'number': n, 'milestone': None} for n in range(1, 251)]
        pulls[-1]['milestone'] = {'title': 'v1'}
        api = FakeGitHub(pulls)
        self.run_job(api, {'schedule': '17 3 * * *'})
        pages = [path for _, path in api.requests if path.startswith('/repos/o/r/pulls?')]
        self.assertEqual(len(pages), 3)
        self.assertEqual(api.patches, [250])

    def test_a_scan_that_never_ends_fails(self):
        def endless(method, path, data=None):
            return [{'number': 1, 'milestone': None}] * 100
        with self.assertRaisesRegex(ValueError, 'exceeded 100 pages'):
            self.reconcile()(endless, 'o/r', {'schedule': 'x'})

    def test_a_malformed_collection_fails(self):
        with self.assertRaisesRegex(ValueError, 'Malformed'):
            self.reconcile()(lambda method, path, data=None: {}, 'o/r', {'schedule': 'x'})


# The comparison of MILESTONE_WORKFLOW.md, "Choosing the refusal rule": each
# case is a pull request with a milestone, the event, the run's actor, and what
# the fake GitHub answers. The columns are the three designs, in the order of
# the guide's table; each verdict is what the run does, and the milestone stays
# on the pull request unless the verdict is "Removed".
COMPARISON_CASES: dict[str, tuple[str, str, dict[str, Any]]] = {
    'Pull request of this repository': ('own', 'someone', {}),
    'Pull request from a fork': ('fork', 'someone', {'read_only': True}),
    'Actor dependabot[bot], read-only token': ('own', 'dependabot[bot]', {'read_only': True}),
    'Sender dependabot[bot], read-only token': ('bot', 'someone', {'read_only': True}),
    'Dependabot run, writable token': ('bot', 'dependabot[bot]', {}),
    'This repository, read-only token': ('own', 'someone', {'read_only': True}),
    'Rate limit on a Dependabot run': ('bot', 'dependabot[bot]', {
        'refuse': (403, 'API rate limit exceeded for installation', {'X-RateLimit-Remaining': '0'}),
        'refuse_reads': True}),
    'Changed 403 message on a Dependabot run': ('bot', 'dependabot[bot]', {
        'refuse': (403, 'Resource not accessible by GitHub Actions', {})}),
}
AUTHORIZATION = 'Fails: authorization failure'
COMPARISON = {  # case: (phrase rule, event only, event rule with a try)
    'Pull request of this repository': ('Removed', 'Removed', 'Removed'),
    'Pull request from a fork': ('Deferred', 'Deferred', 'Deferred'),
    'Actor dependabot[bot], read-only token': (AUTHORIZATION, 'Deferred', 'Deferred'),
    'Sender dependabot[bot], read-only token': ('Deferred', 'Deferred', 'Deferred'),
    'Dependabot run, writable token': ('Removed', 'Deferred', 'Removed'),
    'This repository, read-only token': (AUTHORIZATION, AUTHORIZATION, AUTHORIZATION),
    'Rate limit on a Dependabot run': ('Fails: rate limit', 'Fails: rate limit', 'Fails: rate limit'),
    'Changed 403 message on a Dependabot run': (AUTHORIZATION, 'Deferred', 'Deferred'),
}


@unittest.skipIf(yaml is None and not os.environ.get('GITHUB_ACTIONS'),
                 'PyYAML is not installed: python -m pip install -r .github/requirements.txt')
class MilestoneDesignComparisonTests(unittest.TestCase):
    """Runs every case of the guide's comparison against the workflow's script
    and two models of the alternatives, built from the same script: the phrase
    rule, which accepts a 403 only when its body says "not accessible by
    integration", and the event-only design, which never sends the change on a
    run that the event predicts as read-only and fails on every HTTP error."""

    EVENTS = {
        'own': {'number': 6, 'pull_request': {'head': {'repo': {'full_name': 'o/r'}}}, 'sender': {'login': 'someone'}},
        'fork': {'number': 6, 'pull_request': {'head': {'repo': {'full_name': 'fork/r'}}},
                 'sender': {'login': 'someone'}},
        'bot': {'number': 6, 'pull_request': {'head': {'repo': {'full_name': 'o/r'}}},
                'sender': {'login': 'dependabot[bot]'}},
    }

    @staticmethod
    def script():
        namespace = {'__name__': 'milestones'}
        exec(milestone_script(), namespace)  # trusted: the script under test, from this repository
        return namespace

    def designs(self):
        kept = self.script()

        phrase = self.script()

        def phrase_rule(error, body, repository, event, actor):
            if error.code != 403 or 'pull_request' not in event:
                return False
            if 'not accessible by integration' not in body.lower():
                return False
            head = (event['pull_request'].get('head') or {}).get('repo') or {}
            return head.get('full_name') != repository or (event.get('sender') or {}).get('login') == 'dependabot[bot]'
        phrase['expected_denial'] = phrase_rule

        event_only = self.script()
        event_only['expected_denial'] = lambda *args: False
        try_change = event_only['run']

        def event_run(request, repository, event, publish, actor=''):
            if not event_only['read_only'](repository, event, actor):
                return try_change(request, repository, event, publish, actor)
            try:
                item = request('GET', f"/repos/{repository}/issues/{int(event['number'])}")
            except HTTPError as error:
                body = event_only['body_of'](error)
                print(f"::error title=Milestone change failed ({event_only['refusal'](error, body)})::"
                      f"HTTP {error.code} for {error.url}: {body}")
                raise
            if item.get('milestone') is not None:
                print('::notice title=Milestone left to the daily scan::read-only run')
            publish('## Keep milestones issue-only\n\nLeft to the daily scan.\n')
        return phrase['run'], event_run, kept['run']

    def outcome(self, design, case):
        event_name, actor, fake = COMPARISON_CASES[case]
        api = FakeGitHub([{'number': 6, 'milestone': {'title': 'v1'}}], **fake)
        with unittest.mock.patch('sys.stdout', new_callable=io.StringIO) as out:
            try:
                design(api, 'o/r', json.loads(json.dumps(self.EVENTS[event_name])), lambda text: None, actor)
            except HTTPError:
                kind = re.search(r'Milestone change failed \(([^)]+)\)', out.getvalue())
                if kind is None:
                    self.fail(out.getvalue())
                verdict = f'Fails: {kind.group(1)}'
            else:
                verdict = 'Deferred' if 'left to the daily scan' in out.getvalue() else 'Removed'
        removed = api.items[6]['milestone'] is None
        self.assertEqual(removed, verdict == 'Removed', (case, verdict))
        return verdict

    def test_each_case_ends_as_the_comparison_says(self):
        designs = self.designs()
        self.assertEqual(set(COMPARISON), set(COMPARISON_CASES))
        for case, expected in COMPARISON.items():
            with self.subTest(case=case):
                self.assertEqual(tuple(self.outcome(design, case) for design in designs), expected)

    def test_the_guide_shows_the_same_comparison(self):
        text = (ROOT / 'docs/repo_governance/MILESTONE_WORKFLOW.md').read_text(encoding='utf-8')
        rows = {}
        for line in text.splitlines():
            cells = [cell.strip() for cell in line.strip().strip('|').split('|')]
            if len(cells) == 4 and cells[0] in COMPARISON:
                rows[cells[0]] = tuple(cell.replace('**', '') for cell in cells[1:])
        self.assertEqual(rows, COMPARISON)


class FakeRuns:
    """The two reads of the watch job: the workflow, then its scheduled runs."""

    def __init__(self, runs, **workflow):
        self.workflow = dict({'state': 'active', 'created_at': '2026-01-01T00:00:00Z'}, **workflow)
        self.runs = runs
        self.requests = []

    def __call__(self, method, path):
        self.requests.append((method, path))
        if '/runs?' in path:
            return {'workflow_runs': self.runs}
        return self.workflow


def scheduled_run(created_at, conclusion='success', status='completed', number=1):
    return {'created_at': created_at, 'status': status, 'conclusion': conclusion,
            'html_url': f'https://github.com/o/r/actions/runs/{number}'}


@unittest.skipIf(yaml is None and not os.environ.get('GITHUB_ACTIONS'),
                 'PyYAML is not installed: python -m pip install -r .github/requirements.txt')
class MilestoneWatchTests(unittest.TestCase):
    NOW = datetime(2026, 12, 18, 12, 0, tzinfo=timezone.utc)

    def namespace(self):
        namespace = {'__name__': 'watch'}
        exec(milestone_script('watch'), namespace)  # trusted: the script under test, from this repository
        return namespace

    def check(self, runs, **workflow):
        api = FakeRuns(runs, **workflow)
        return self.namespace()['check'](api, 'o/r', 'pr-milestones.yml', self.NOW), api

    def test_a_recent_successful_run_passes(self):
        (problems, facts), api = self.check([scheduled_run('2026-12-18T03:20:00Z')])
        self.assertEqual(problems, [])
        self.assertIn('2026-12-18T03:20:00Z', facts[0])
        self.assertEqual(api.requests[1][1],
                         '/repos/o/r/actions/workflows/pr-milestones.yml/runs?event=schedule&per_page=20')

    def test_a_run_that_is_late_by_hours_still_passes(self):
        # The previous day's run, seen just before today's has started.
        (problems, _), _ = self.check([scheduled_run('2026-12-17T05:30:00Z')])
        self.assertEqual(problems, [])

    def test_a_run_started_many_hours_late_still_passes(self):
        # Two runs 40 hours apart, the second seen just before the third.
        (problems, _), _ = self.check([scheduled_run('2026-12-16T20:00:00Z')])
        self.assertEqual(problems, [])

    def test_one_dropped_run_is_tolerated(self):
        (problems, _), _ = self.check([scheduled_run('2026-12-16T03:20:00Z')])
        self.assertEqual(problems, [])

    def test_three_missing_days_fail(self):
        (problems, _), _ = self.check([scheduled_run('2026-12-14T03:20:00Z', number=7)])
        self.assertEqual(len(problems), 1)
        self.assertIn('more than 72 hours ago', problems[0])
        self.assertIn('actions/runs/7', problems[0])

    def test_no_scheduled_run_in_an_old_workflow_fails(self):
        (problems, _), _ = self.check([])
        self.assertEqual(len(problems), 1)
        self.assertIn('No scheduled run exists', problems[0])

    def test_no_scheduled_run_in_a_new_workflow_is_not_yet_a_failure(self):
        (problems, facts), _ = self.check([], created_at='2026-12-18T01:00:00Z')
        self.assertEqual(problems, [])
        self.assertIn('No scheduled run yet', facts[0])

    def test_an_unsuccessful_run_fails_with_its_conclusion(self):
        for conclusion in ('failure', 'cancelled', 'timed_out'):
            with self.subTest(conclusion=conclusion):
                (problems, _), _ = self.check([scheduled_run('2026-12-18T03:20:00Z', conclusion, number=9)])
                self.assertEqual(len(problems), 1)
                self.assertIn(f'ended {conclusion}', problems[0])
                self.assertIn('actions/runs/9', problems[0])

    def test_a_stale_and_unsuccessful_run_reports_both(self):
        (problems, _), _ = self.check([scheduled_run('2026-12-10T03:20:00Z', 'failure')])
        self.assertEqual(len(problems), 2)

    def test_a_run_in_progress_is_judged_by_the_last_finished_one(self):
        runs = [scheduled_run('2026-12-18T03:20:00Z', None, 'in_progress', 2),
                scheduled_run('2026-12-17T03:20:00Z', 'success', 'completed', 1)]
        (problems, _), _ = self.check(runs)
        self.assertEqual(problems, [])
        runs[1] = scheduled_run('2026-12-17T03:20:00Z', 'failure', 'completed', 1)
        (problems, _), _ = self.check(runs)
        self.assertEqual(len(problems), 1)

    def test_the_newest_run_counts_whatever_the_order_of_the_list(self):
        runs = [scheduled_run('2026-12-10T03:20:00Z', 'failure', number=1),
                scheduled_run('2026-12-18T03:20:00Z', 'success', number=2)]
        (problems, _), _ = self.check(runs)
        self.assertEqual(problems, [])

    def test_a_disabled_workflow_fails(self):
        for state in ('disabled_inactivity', 'disabled_manually'):
            with self.subTest(state=state):
                (problems, _), api = self.check([scheduled_run('2026-12-18T03:20:00Z')], state=state)
                self.assertEqual(len(problems), 1)
                self.assertIn(state, problems[0])
                self.assertEqual(len(api.requests), 1, 'no run is read for a disabled workflow')

    def test_main_names_the_workflow_from_its_reference_and_exits_nonzero_on_a_problem(self):
        namespace = self.namespace()
        calls = []

        class Response(io.BytesIO):
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

        def urlopen(request, timeout):
            calls.append(request.full_url)
            if '/runs?' in request.full_url:
                return Response(json.dumps({'workflow_runs': []}).encode())
            return Response(json.dumps({'state': 'active', 'created_at': '2020-01-01T00:00:00Z'}).encode())
        namespace['urlopen'] = urlopen
        with tempfile.TemporaryDirectory() as directory:
            summary = Path(directory) / 'summary.md'
            env = {'GITHUB_REPOSITORY': 'o/r', 'GH_TOKEN': 'token', 'GITHUB_API_URL': 'https://api.example',
                   'GITHUB_STEP_SUMMARY': str(summary),
                   'GITHUB_WORKFLOW_REF': 'o/r/.github/workflows/pr-milestones.yml@refs/heads/main'}
            with unittest.mock.patch.dict(os.environ, env), \
                    unittest.mock.patch('sys.stdout', new_callable=io.StringIO) as out:
                with self.assertRaises(SystemExit) as raised:
                    namespace['main']()
            text = summary.read_text(encoding='utf-8')
        self.assertEqual(raised.exception.code, 1)
        self.assertEqual(calls[0], 'https://api.example/repos/o/r/actions/workflows/pr-milestones.yml')
        self.assertIn('::error title=Scheduled scan is not healthy::', out.getvalue())
        self.assertIn('No scheduled run exists', text)


def traffic_alert_script():
    steps = workflows()['traffic-history.yml']['jobs']['alert']['steps']
    return next(step for step in steps if step['name'] == 'Open the alert issue, if one is due')['run']


# A gh that answers the milestone lookup with real jq over a fixed list, as
# gh --jq does, finds no existing issue, and records every call.
FAKE_GH = """#!/usr/bin/env bash
set -euo pipefail
printf '%s\\n' "$*" >> "$GH_CALLS"
if [ "$1" = api ]; then
  while [ "$1" != --jq ]; do shift; done
  jq -r "$2" "$MILESTONES"
elif [ "$1 $2" = "issue list" ]; then
  echo 0
fi
"""
SNAPSHOT_HEADER = ('snapshot_date,collected_at,observed_at,first_date,last_date,views_14d,'
                   'unique_views_14d,clones_14d,unique_clones_14d,stars,forks,watchers,open_issues\n')


@unittest.skipUnless((WORKFLOWS / 'traffic-history.yml').is_file(),
                     '.github/workflows/traffic-history.yml does not exist')
@unittest.skipIf(yaml is None and not os.environ.get('GITHUB_ACTIONS'),
                 'PyYAML is not installed: python -m pip install -r .github/requirements.txt')
@unittest.skipIf((shutil.which('bash') is None or shutil.which('jq') is None)
                 and not os.environ.get('GITHUB_ACTIONS'), 'bash and jq are needed')
class TrafficAlertScriptTests(unittest.TestCase):
    """The alert step, run with bash against a fake gh and a collected history."""

    def run_step(self, latest_views, milestones):
        """Two snapshots, 2026-10-13 and 2026-10-14; return the result and the gh calls."""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / 'source').symlink_to(ROOT, target_is_directory=True)
            data = root / 'history/data'
            data.mkdir(parents=True)
            rows = ''.join(f'{day},{day}T06:00:00Z,{day}T06:00:00Z,{day},{day},{views},1,1,1,1,0,1,4\n'
                           for day, views in (('2026-10-13', 50), ('2026-10-14', latest_views)))
            (data / 'snapshots.csv').write_text(SNAPSHOT_HEADER + rows, encoding='utf-8')
            bin_dir = root / 'bin'
            bin_dir.mkdir()
            (bin_dir / 'gh').write_text(FAKE_GH, encoding='utf-8')
            (bin_dir / 'gh').chmod(0o755)
            (bin_dir / 'python').symlink_to(sys.executable)
            (root / 'milestones.json').write_text(json.dumps(milestones), encoding='utf-8')
            (root / 'temp').mkdir()
            (root / 'step.sh').write_text(traffic_alert_script(), encoding='utf-8')
            env = dict(os.environ, PATH=f'{bin_dir}{os.pathsep}{os.environ["PATH"]}',
                       RUNNER_TEMP=str(root / 'temp'), GH_TOKEN='test-token', GH_REPO='o/r',
                       GH_CALLS=str(root / 'calls.txt'), MILESTONES=str(root / 'milestones.json'),
                       PYTHONDONTWRITEBYTECODE='1')
            result = subprocess.run(['bash', '--noprofile', '--norc', '-eo', 'pipefail', 'step.sh'],
                                    cwd=root, env=env, capture_output=True, text=True,
                                    encoding='utf-8', timeout=60, check=False)
            calls_file = root / 'calls.txt'
            calls = calls_file.read_text(encoding='utf-8').splitlines() if calls_file.exists() else []
        return result, calls

    def test_a_run_with_no_alert_due_needs_no_milestone(self):
        result, calls = self.run_step(50, [])
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn('No alert', result.stdout)
        self.assertEqual(calls, [], 'no milestone lookup and no issue without an alert')

    def test_the_milestone_is_due_after_the_snapshot_date_not_the_job_date(self):
        # Both milestones are overdue by the job's clock; only the snapshot date counts.
        milestones = [{'title': 'Same day', 'due_on': '2026-10-14T07:00:00Z'},
                      {'title': 'Next day', 'due_on': '2026-10-15T07:00:00Z'}]
        result, calls = self.run_step(500, milestones)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertTrue(calls[0].startswith('api repos/o/r/milestones?state=open'), calls)
        created = [call for call in calls if call.startswith('issue create')]
        self.assertEqual(len(created), 1, calls)
        self.assertIn('--title Traffic alert: 2026-10-14', created[0])
        self.assertTrue(created[0].endswith('--milestone Next day'), created[0])

    def test_an_alert_with_no_milestone_after_the_snapshot_date_fails(self):
        result, calls = self.run_step(500, [{'title': 'Same day', 'due_on': '2026-10-14T07:00:00Z'},
                                            {'title': 'Undated', 'due_on': None}])
        self.assertEqual(result.returncode, 1)
        self.assertIn('::error::No open milestone due after the collection date 2026-10-14',
                      result.stdout)
        self.assertFalse([call for call in calls if call.startswith('issue')], calls)


def run_step(run, environment, stubs, folder):
    """Run a step's script as GitHub's bash does, with commands replaced by stubs."""
    bin_folder = Path(folder, 'bin')
    bin_folder.mkdir()
    for name, script in stubs.items():
        stub = bin_folder / name
        stub.write_text(f'#!/bin/sh\n{script}\n', encoding='utf-8')
        stub.chmod(0o755)
    summary, output = Path(folder, 'summary'), Path(folder, 'output')
    summary.write_text('', encoding='utf-8')
    output.write_text('', encoding='utf-8')
    env = {**os.environ, **environment,
           'PATH': f"{bin_folder}{os.pathsep}{os.environ['PATH']}",
           'GITHUB_OUTPUT': str(output), 'GITHUB_STEP_SUMMARY': str(summary),
           'GITHUB_REPOSITORY': 'owner/project'}
    completed = subprocess.run(['bash', '--noprofile', '--norc', '-e', '-o', 'pipefail',
                                '-c', run], env=env, cwd=folder, capture_output=True,
                               text=True, check=False)
    return (completed.returncode, output.read_text(encoding='utf-8'),
            summary.read_text(encoding='utf-8'), completed.stdout)


def step_named(workflow, job, name):
    return next(step for step in workflows()[workflow]['jobs'][job]['steps']
                if step.get('name') == name)


@unittest.skipUnless(shutil.which('bash'), 'needs bash')
class PrivateProfileTests(unittest.TestCase):
    """The workflows in a private repository on a plan without GitHub Code
    Security or Enterprise Cloud: every control that cannot run says so, and
    nothing leaves GitHub."""

    def test_every_gated_job_writes_not_available_on_its_skip_path(self):
        for capability, (workflow, job, step, gated) in CAPABILITY_GATES.items():
            with self.subTest(capability=capability):
                run = step_named(workflow, job, step)['run']
                line = next((line for line in run.splitlines()
                             if f'NOT AVAILABLE: {capability} (' in line
                             and 'GITHUB_STEP_SUMMARY' in line), None)
                if line is None:
                    # A line continued onto the next one.
                    joined = run.replace('\\\n', ' ')
                    line = next((line for line in joined.splitlines()
                                 if f'NOT AVAILABLE: {capability} (' in line
                                 and 'GITHUB_STEP_SUMMARY' in line), None)
                self.assertIsNotNone(line, f'{workflow} {step} writes no NOT AVAILABLE line')
                for gated_job in gated:
                    condition = str(workflows()[workflow]['jobs'][gated_job].get('if', ''))
                    self.assertTrue(condition, f'{workflow} {gated_job} is not gated')

    def test_code_scanning_reports_not_available_in_the_private_profile(self):
        run = step_named(*CAPABILITY_GATES['code scanning'][:3])['run']
        cases = (('public', '', 'true'), ('private', '', 'false'), ('internal', '', 'false'),
                 ('private', 'disabled', 'false'), ('private', 'enabled', 'true'))
        for visibility, opt_in, enabled in cases:
            with self.subTest(visibility=visibility, opt_in=opt_in), \
                    tempfile.TemporaryDirectory() as folder:
                status, output, summary, _ = run_step(
                    run, {'CODE_SCANNING': opt_in, 'GH_TOKEN': 'x'},
                    {'gh': f'echo {visibility}'}, folder)
                self.assertEqual(status, 0)
                self.assertEqual(output, f'enabled={enabled}\n')
                if enabled == 'true':
                    self.assertEqual(summary, '')
                else:
                    self.assertEqual(summary, f'NOT AVAILABLE: code scanning (the repository is '
                                              f'{visibility} and CODE_SCANNING is not '
                                              f'"enabled"); no analysis ran.\n')
                self.assertNotIn('pass', summary.lower())
        # A visibility that cannot be read fails the job: no analysis is
        # skipped quietly.
        with tempfile.TemporaryDirectory() as folder:
            status, output, summary, _ = run_step(run, {'CODE_SCANNING': ''},
                                                  {'gh': 'exit 1'}, folder)
            self.assertNotEqual(status, 0)
            self.assertEqual((output, summary), ('', ''))

    def test_scorecard_reports_not_available_in_the_private_profile(self):
        run = step_named(*CAPABILITY_GATES['OpenSSF Scorecard'][:3])['run']
        for visibility, public in (('public', 'true'), ('private', 'false'),
                                   ('internal', 'false')):
            with self.subTest(visibility=visibility), tempfile.TemporaryDirectory() as folder:
                status, output, summary, _ = run_step(run, {'GH_TOKEN': 'x'},
                                                      {'gh': f'echo {visibility}'}, folder)
                self.assertEqual((status, output), (0, f'public={public}\n'))
                self.assertEqual(summary, '' if public == 'true' else
                                 f'NOT AVAILABLE: OpenSSF Scorecard (the repository is '
                                 f'{visibility}, and Scorecard publishes its results); no '
                                 'analysis ran.\n')
        with tempfile.TemporaryDirectory() as folder:
            status, output, summary, _ = run_step(run, {}, {'gh': 'exit 1'}, folder)
            self.assertNotEqual(status, 0)
            self.assertEqual((output, summary), ('', ''))

    def test_an_unattested_release_says_so_in_its_notes_and_summary(self):
        run = step_named(*CAPABILITY_GATES['build provenance attestation'][:3])['run']
        for attested in ('success', 'skipped'):
            with self.subTest(attested=attested), tempfile.TemporaryDirectory() as folder:
                Path(folder, 'dist').mkdir()
                Path(folder, 'dist', 'project-1.2.0-source.tar.gz').write_bytes(b'bundle')
                status, _, summary, stdout = run_step(
                    run, {'GH_TOKEN': 'x', 'TAG': 'v1.2.0', 'ATTESTED': attested},
                    {'git': 'exit 0', 'python': 'echo "v1.2.0 - Release"',
                     'gh': 'echo "gh $*"; cat notes.md'}, folder)
                self.assertEqual(status, 0)
                self.assertIn('gh release create v1.2.0 --draft', stdout)
                if attested == 'success':
                    self.assertEqual(summary, '')
                    self.assertNotIn('no build provenance attestation', stdout)
                else:
                    self.assertEqual(summary, 'NOT AVAILABLE: build provenance attestation '
                                              '(this private repository does not enable '
                                              'RELEASE_ATTESTATIONS); the bundle is not '
                                              'attested.\n')
                    self.assertIn('The source bundle has no build provenance attestation: '
                                  'this private repository does not enable '
                                  'RELEASE_ATTESTATIONS.', stdout)

    def test_the_draft_is_attested_wherever_the_repository_is_public(self):
        jobs = workflows()['release.yml']['jobs']
        self.assertEqual(jobs['attest']['if'],
                         "github.event_name == 'push' && (github.event.repository.private == "
                         "false || vars.RELEASE_ATTESTATIONS == 'enabled')")
        self.assertIn("needs.attest.result == 'success' || needs.attest.result == 'skipped'",
                      jobs['draft']['if'])

    def test_every_action_is_classified_by_where_it_sends_data(self):
        for name, document in workflows().items():
            for job_id, job in document['jobs'].items():
                for step in job.get('steps', []):
                    uses = step.get('uses')
                    if not uses or uses.startswith('./'):
                        continue
                    action = uses.split('@', 1)[0]
                    with self.subTest(workflow=name, job=job_id, action=action):
                        self.assertIn(action, ACTION_DESTINATIONS)
                        if ACTION_DESTINATIONS[action] == PUBLIC_ONLY:
                            self.assertIn("needs.visibility.outputs.public == 'true'",
                                          str(job.get('if', '')))

    def test_no_step_sends_repository_content_outside_github(self):
        seen = set()
        for name, document in workflows().items():
            for job_id, job in document['jobs'].items():
                for step in job.get('steps', []):
                    run = step.get('run')
                    if not run:
                        continue
                    code = '\n'.join(line for line in run.splitlines()
                                     if not line.strip().startswith('#'))
                    key = (name, job_id, step.get('name'))
                    with self.subTest(step=key):
                        hosts = set(re.findall(r'https?://([A-Za-z0-9.-]+)', code))
                        self.assertLessEqual(hosts, GITHUB_HOSTS)
                        self.assertIsNone(UPLOAD_OPTIONS.search(code) if re.search(
                            r'\b(?:curl|wget)\b', code) else None)
                        if NETWORK_COMMANDS.search(code):
                            self.assertIn(key, OUTBOUND_STEPS)
                            seen.add(key)
        # No stale entry: each listed step of a workflow that exists (the
        # traffic collection is optional) still reaches the network.
        present = set(workflows())
        self.assertEqual({key for key in OUTBOUND_STEPS if key[0] in present} - seen, set())

    def test_the_outbound_rule_rejects_an_upload_and_an_unknown_action(self):
        upload = 'curl --silent -T report.json https://reports.example.net/upload'
        self.assertTrue(NETWORK_COMMANDS.search(upload))
        self.assertTrue(UPLOAD_OPTIONS.search(upload))
        self.assertNotIn('reports.example.net', GITHUB_HOSTS)
        for text in ('curl -d @report.json "$URL"', 'curl --data-binary @x "$URL"',
                     'curl -F file=@x "$URL"', 'curl -X POST "$URL"', 'wget --post-file=x u'):
            with self.subTest(text=text):
                self.assertTrue(UPLOAD_OPTIONS.search(text))
        for text in ('curl --silent --fail-with-body --output "$RAW/x.json" "$API"',
                     'curl -sSfL -o actionlint.tar.gz "$url"'):
            with self.subTest(text=text):
                self.assertIsNone(UPLOAD_OPTIONS.search(text))
        self.assertNotIn('example/upload-report', ACTION_DESTINATIONS)


if __name__ == '__main__':
    unittest.main()
