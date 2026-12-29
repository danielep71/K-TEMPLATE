"""Security rules for every job that may run on a self-hosted runner.

The rules are those of docs/repo_governance/RUNNERS.md#-self-hosted-security.
A job may run on a self-hosted runner when its ``runs-on`` names the
``self-hosted`` label or a runner group, or takes its value from an
expression. Each rule fails closed: a form this check does not recognise is a
problem, not a pass.
"""

# mypy checks the bodies of these tests but does not require them to be annotated.
# mypy: disallow-untyped-defs=False, disallow-incomplete-defs=False, disallow-untyped-calls=False

import json
import os
import re
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'tests'))

from test_workflow_controls import WORKFLOWS, load_text, workflows  # noqa: E402

try:
    import yaml
except ImportError:  # pragma: no cover - exercised only without the parser
    yaml = None

GUIDE = 'docs/repo_governance/RUNNERS.md'
# The events whose code a writer of the repository has chosen to run.
ALLOWED_TRIGGERS = {'push', 'pull_request', 'workflow_dispatch', 'schedule'}
# The condition every self-hosted job of a workflow started by pull_request
# carries: a pull request runs only from a branch of this repository, opened by
# a person, in a private repository. Other conditions may follow it after "&&".
PULL_REQUEST_GATE = (
    "github.event_name != 'pull_request' || "
    "(github.event.pull_request.head.repo.full_name == github.repository && "
    "github.event.pull_request.user.type != 'Bot' && "
    "github.event.repository.private)"
)
# The contexts a self-hosted job's runs-on expression may read: repository
# variables, the outputs of a job it needs, a choice input and a literal matrix.
TRUSTED_ROUTING = {'vars', 'needs', 'inputs', 'matrix'}
CONTEXT = re.compile(r'(?<![\w.-])(github|env|inputs|vars|needs|matrix|steps|job|jobs|runner'
                     r'|secrets|strategy)(?=\s*[.\[])')
# The exceptions of this repository to the rules, by (workflow, job, rule),
# each with its reason. Empty until the project records one; the guide says how.
EXCEPTIONS: dict[tuple[str, str, str], str] = {}


def expressions(value):
    """The text inside every ${{ }} of a value, as one string."""
    return ' '.join(re.findall(r'\$\{\{(.*?)\}\}', json.dumps(value, default=str)))


def normalized(condition):
    text = str(condition).strip()
    match = re.fullmatch(r'\$\{\{(.*)\}\}', text, re.S)
    return ' '.join((match[1] if match else text).split())


def may_run_self_hosted(runs_on):
    if isinstance(runs_on, dict):
        return True
    labels = runs_on if isinstance(runs_on, list) else [runs_on]
    return any('${{' in str(label) or str(label) == 'self-hosted' for label in labels)


def triggers(document):
    events = document.get('on')
    if isinstance(events, str):
        return {events: None}
    if isinstance(events, list):
        return {event: None for event in events}
    return dict(events or {})


def protected_branches(root=ROOT):
    """The branches Repository integrity checks on push: the default and release branches."""
    document = load_text((root / '.github/workflows/repository-integrity.yml')
                         .read_text(encoding='utf-8'))
    return set(document['on']['push']['branches'])


def routing_problems(document, job):
    problems = []
    text = expressions(job['runs-on'])
    dispatch = triggers(document).get('workflow_dispatch') or {}
    for context in CONTEXT.findall(text):
        if context not in TRUSTED_ROUTING:
            problems.append(f'runs-on reads the {context} context')
    for name in re.findall(r'inputs\s*\.\s*([\w-]+)', text):
        if (dispatch.get('inputs') or {}).get(name, {}).get('type') != 'choice':
            problems.append(f'runs-on reads the input {name}, which is not a fixed choice')
    if re.search(r'(?<![\w.-])inputs\s*\[', text):
        problems.append('runs-on reads the inputs context by index')
    if 'matrix' in CONTEXT.findall(text) and '${{' in json.dumps(job.get('strategy'), default=str):
        problems.append('runs-on reads a matrix built from an expression')
    return problems


def trigger_problems(document, job, branches):
    problems = []
    events = triggers(document)
    for event in sorted(set(events) - ALLOWED_TRIGGERS):
        problems.append(('trigger', f'started by {event}'))
    push = events.get('push', False)
    if push is not False:
        filters = push or {}
        if 'branches' not in filters or set(filters) - {'branches', 'paths', 'paths-ignore'}:
            problems.append(('push', 'push must list its branches, and nothing but branches '
                                     'and paths'))
        elif not set(filters['branches']) <= branches:
            problems.append(('push', f'push to a branch outside {sorted(branches)}'))
    if 'pull_request' in events:
        condition = normalized(job.get('if', ''))
        if condition != PULL_REQUEST_GATE and not condition.startswith(
                f'({PULL_REQUEST_GATE}) && '):
            problems.append(('pull-request', 'the job does not start with the pull-request gate'))
    return problems


def access_problems(job):
    problems = []
    permissions = job.get('permissions')
    if not isinstance(permissions, dict):
        problems.append(('permissions', 'the job does not list its permissions'))
    else:
        for scope, level in permissions.items():
            if level not in ('read', 'none'):
                problems.append(('permissions', f'{scope}: {level}'))
    for index, step in enumerate(job.get('steps') or []):
        if str(step.get('uses', '')).startswith('actions/checkout@'):
            options = step.get('with') or {}
            if options.get('clean', True) is not True:
                problems.append(('checkout', f'step {index + 1} keeps the workspace (clean)'))
            if options.get('persist-credentials') is not False:
                problems.append(('checkout', f'step {index + 1} keeps the token in .git/config'))
    for secret in sorted(set(re.findall(r'secrets\s*\.\s*([\w-]+)|secrets\s*\[',
                                        json.dumps(job, default=str)))):
        if secret != 'GITHUB_TOKEN':
            problems.append(('secret', f'uses the secret {secret or "by index"}'))
    if 'secrets' in job:
        problems.append(('secret', 'passes secrets to a reusable workflow'))
    return problems


def job_problems(document, job, branches):
    """The (rule, detail) pairs a self-hosted job breaks."""
    return [*trigger_problems(document, job, branches),
            *(('routing', detail) for detail in routing_problems(document, job)),
            *access_problems(job)]


def security_problems(documents, branches, exceptions=None):
    """Every rule a self-hosted job of ``documents`` breaks, less the recorded exceptions."""
    exceptions = EXCEPTIONS if exceptions is None else exceptions
    problems = []
    for name, document in sorted(documents.items()):
        for job_id, job in (document.get('jobs') or {}).items():
            if 'uses' in job:
                # A reusable workflow's jobs are checked in its own file, where
                # workflow_call is not an allowed trigger.
                continue
            if not may_run_self_hosted(job.get('runs-on')):
                continue
            for rule, detail in job_problems(document, job, branches):
                if not exceptions.get((name, job_id, rule)):
                    problems.append(f'{name} job {job_id}: {rule}: {detail}')
    return problems


COMPLIANT = f"""
name: Excel check
on:
  push:
    branches: [main, "release/**"]
  pull_request:
  workflow_dispatch:
    inputs:
      runner:
        type: choice
        options: [hosted, self-hosted]
  schedule:
    - cron: "17 3 * * *"
permissions: {{}}
jobs:
  excel:
    if: "${{{{ {PULL_REQUEST_GATE} }}}}"
    runs-on: [self-hosted, windows, x64, excel]
    permissions:
      contents: read
    timeout-minutes: 60
    steps:
      - uses: actions/checkout@0000000000000000000000000000000000000000 # v6.0.0
        with:
          persist-credentials: false
      - run: echo build
        env:
          GITHUB_TOKEN: ${{{{ secrets.GITHUB_TOKEN }}}}
"""
BRANCHES = {'main', 'release/**'}


def compliant():
    return load_text(COMPLIANT)


@unittest.skipIf(yaml is None and not os.environ.get('GITHUB_ACTIONS'),
                 'PyYAML is not installed; see .github/requirements.txt')
class SelfHostedSecurityTests(unittest.TestCase):
    def problems(self, document, exceptions=None):
        return security_problems({'excel.yml': document}, BRANCHES, exceptions or {})

    def assertRule(self, document, rule):
        problems = self.problems(document)
        self.assertTrue(problems, 'the fixture breaks no rule')
        self.assertTrue(all(f': {rule}: ' in problem for problem in problems), problems)

    def test_every_workflow_of_this_repository_meets_the_rules(self):
        self.assertEqual(security_problems(workflows(), protected_branches()), [])

    def test_every_exception_names_a_job_and_gives_a_reason(self):
        documents = workflows()
        for (name, job_id, rule), reason in EXCEPTIONS.items():
            with self.subTest(exception=(name, job_id, rule)):
                self.assertIn(job_id, documents.get(name, {}).get('jobs', {}))
                self.assertTrue(reason.strip())

    def test_the_guide_states_the_gate_and_the_exception_list(self):
        text = (ROOT / GUIDE).read_text(encoding='utf-8')
        self.assertIn(PULL_REQUEST_GATE, ' '.join(text.split()))
        self.assertIn('`EXCEPTIONS`', text)
        self.assertIn('tests/test_runner_security.py', text)

    def test_a_compliant_self_hosted_job_passes(self):
        self.assertEqual(self.problems(compliant()), [])

    def test_a_github_hosted_job_is_not_checked(self):
        document = compliant()
        document['on']['pull_request_target'] = None
        document['jobs']['excel']['runs-on'] = 'ubuntu-24.04'
        self.assertEqual(self.problems(document), [])

    def test_a_runner_group_or_a_routed_job_is_checked(self):
        for runs_on in ({'group': 'excel'}, '${{ vars.RUNNER }}', ['${{ vars.RUNNER }}']):
            with self.subTest(runs_on=runs_on):
                document = compliant()
                document['jobs']['excel']['runs-on'] = runs_on
                document['on']['issue_comment'] = None
                self.assertRule(document, 'trigger')

    def test_a_forbidden_trigger_fails(self):
        for event in ('pull_request_target', 'issue_comment', 'workflow_run', 'workflow_call',
                      'pull_request_review', 'merge_group'):
            with self.subTest(event=event):
                document = compliant()
                document['on'][event] = None
                self.assertRule(document, 'trigger')
        self.assertRule(load_text(COMPLIANT.replace(
            '  pull_request:\n', '  pull_request:\n  pull_request_target:\n')), 'trigger')

    def test_a_trigger_written_as_a_list_or_a_word_is_read(self):
        for events in (['push', 'issue_comment'], 'pull_request_target'):
            with self.subTest(events=events):
                document = compliant()
                document['on'] = events
                self.assertIn('trigger', ' '.join(self.problems(document)))

    def test_a_pull_request_without_the_full_gate_fails(self):
        clauses = {
            'fork': 'github.event.pull_request.head.repo.full_name == github.repository && ',
            'bot': " github.event.pull_request.user.type != 'Bot' &&",
            'public': ' && github.event.repository.private',
        }
        for case, clause in clauses.items():
            with self.subTest(case=case):
                document = compliant()
                self.assertIn(clause, PULL_REQUEST_GATE)
                document['jobs']['excel']['if'] = PULL_REQUEST_GATE.replace(clause, '')
                self.assertRule(document, 'pull-request')
        for condition in (None, f'{PULL_REQUEST_GATE} || true', f'always() || {PULL_REQUEST_GATE}',
                          f'{PULL_REQUEST_GATE} && always()'):
            with self.subTest(condition=condition):
                document = compliant()
                if condition is None:
                    del document['jobs']['excel']['if']
                else:
                    document['jobs']['excel']['if'] = condition
                self.assertRule(document, 'pull-request')

    def test_a_further_condition_after_the_gate_passes(self):
        document = compliant()
        document['jobs']['excel']['if'] = f"${{{{ ({PULL_REQUEST_GATE}) && vars.EXCEL == 'on' }}}}"
        self.assertEqual(self.problems(document), [])

    def test_a_workflow_without_pull_request_needs_no_gate(self):
        document = compliant()
        del document['on']['pull_request']
        del document['jobs']['excel']['if']
        self.assertEqual(self.problems(document), [])

    def test_a_push_outside_the_protected_branches_fails(self):
        for push in ({'branches': ['feature/**']}, None, {'tags': ['v*']},
                     {'branches': ['main'], 'tags': ['v*']}, {'branches-ignore': ['x']}):
            with self.subTest(push=push):
                document = compliant()
                document['on']['push'] = push
                self.assertRule(document, 'push')

    def test_routing_from_the_event_or_a_free_text_input_fails(self):
        document = compliant()
        document['on']['workflow_dispatch']['inputs']['label'] = {'type': 'string'}
        for runs_on in ('${{ github.event.pull_request.head.ref }}', '${{ github.head_ref }}',
                        '${{ inputs.label }}', "${{ inputs['runner'] }}", '${{ env.RUNNER }}',
                        '${{ steps.pick.outputs.runner }}',
                        ['self-hosted', '${{ github.event.inputs.runner }}']):
            with self.subTest(runs_on=runs_on):
                document['jobs']['excel']['runs-on'] = runs_on
                self.assertRule(document, 'routing')

    def test_routing_from_trusted_configuration_passes(self):
        for runs_on in ('${{ vars.EXCEL_RUNNER }}', '${{ fromJSON(needs.route.outputs.labels) }}',
                        "${{ inputs.runner == 'hosted' && 'ubuntu-24.04' || 'self-hosted' }}"):
            with self.subTest(runs_on=runs_on):
                document = compliant()
                document['jobs']['excel']['runs-on'] = runs_on
                self.assertEqual(self.problems(document), [])

    def test_routing_from_a_matrix_passes_only_when_the_matrix_is_literal(self):
        document = compliant()
        document['jobs']['excel']['runs-on'] = '${{ matrix.runner }}'
        document['jobs']['excel']['strategy'] = {'matrix': {'runner': ['self-hosted']}}
        self.assertEqual(self.problems(document), [])
        document['jobs']['excel']['strategy'] = {
            'matrix': {'runner': '${{ fromJSON(github.event.inputs.list) }}'}}
        self.assertRule(document, 'routing')

    def test_a_checkout_that_keeps_state_or_credentials_fails(self):
        for options in ({'persist-credentials': False, 'clean': False}, {},
                        {'persist-credentials': True}, None):
            with self.subTest(options=options):
                document = compliant()
                step = document['jobs']['excel']['steps'][0]
                if options is None:
                    del step['with']
                else:
                    step['with'] = options
                self.assertRule(document, 'checkout')

    def test_a_write_permission_or_unlisted_permissions_fail(self):
        for permissions in ({'contents': 'write'}, {'contents': 'read', 'issues': 'write'},
                            'write-all', 'read-all', None):
            with self.subTest(permissions=permissions):
                document = compliant()
                if permissions is None:
                    del document['jobs']['excel']['permissions']
                else:
                    document['jobs']['excel']['permissions'] = permissions
                self.assertRule(document, 'permissions')

    def test_a_secret_other_than_the_job_token_fails(self):
        for value in ('${{ secrets.APP_KEY }}', "${{ secrets['APP_KEY'] }}"):
            with self.subTest(value=value):
                document = compliant()
                document['jobs']['excel']['steps'][1]['env'] = {'KEY': value}
                self.assertRule(document, 'secret')

    def test_a_recorded_exception_lifts_only_its_own_rule(self):
        document = compliant()
        document['jobs']['excel']['steps'][1]['env'] = {'KEY': '${{ secrets.APP_KEY }}'}
        document['on']['issue_comment'] = None
        exceptions = {('excel.yml', 'excel', 'secret'): 'The signing key, read in one step.'}
        problems = self.problems(document, exceptions)
        self.assertEqual(len(problems), 1)
        self.assertIn(': trigger: ', problems[0])
        self.assertTrue(self.problems(document, {('excel.yml', 'excel', 'secret'): ' '}))

    def test_the_protected_branches_are_those_of_repository_integrity(self):
        branches = protected_branches()
        self.assertIn('release/**', branches)
        self.assertTrue((WORKFLOWS / 'repository-integrity.yml').is_file())
        self.assertEqual(len(branches), 2)


if __name__ == '__main__':
    unittest.main()
