"""Security rules for every job that may run on a self-hosted runner.

The rules are those of docs/repo_governance/RUNNERS.md#-self-hosted-security.
A job may run on a self-hosted runner unless its ``runs-on`` is a single
GitHub-hosted image label, such as ``ubuntu-24.04``. Each rule fails closed: a form this check does not recognise is a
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

from test_workflow_controls import WORKFLOWS, concurrency_problems, load_text, workflows  # noqa: E402

sys.path.insert(0, str(ROOT / 'tools'))

import runner_routing  # noqa: E402

try:
    import yaml
except ImportError:  # pragma: no cover - exercised only without the parser
    yaml = None

GUIDE = 'docs/repo_governance/RUNNERS.md'
# The events whose code a writer of the repository has chosen to run.
ALLOWED_TRIGGERS = {'push', 'pull_request', 'workflow_dispatch', 'schedule'}
# The condition every self-hosted job of a workflow started by pull_request
# carries: a pull request runs only from a branch of this repository, opened by
# a person, in a private repository. Other conditions may follow it after "&&",
# in one pair of brackets, so that none can widen it.
PULL_REQUEST_GATE = (
    "github.event_name != 'pull_request' || "
    "(github.event.pull_request.head.repo.full_name == github.repository && "
    "github.event.pull_request.user.type != 'Bot' && "
    "github.event.repository.private)"
)
# A runs-on expression that applies the gate itself, as the runner allowlist
# routes a job (docs/repo_governance/RUNNERS.md, "Setting the profile"): a profile
# condition on one repository variable, the gate, one literal label list and
# one GitHub-hosted label. A pull request the gate refuses then runs the job on
# the hosted label: the job still runs, so a required check is never skipped.
GATED_ROUTE = re.compile(
    r"contains\(fromJSON\('\[(?:\"[A-Z_]+\")(?:,\"[A-Z_]+\")*\]'\), vars\.[A-Z][A-Z0-9_]*\)"
    r" && \(" + re.escape(PULL_REQUEST_GATE) + r"\)"
    r" && fromJSON\('(?P<labels>\[[^'\\]*\])'\) \|\| '(?P<hosted>[\w.-]+)'")
# The contexts a self-hosted job's runs-on expression may read: repository
# variables, a choice input, a literal matrix, and the output of a job it needs
# when that output is itself computed from these contexts.
TRUSTED_ROUTING = {'vars', 'needs', 'inputs', 'matrix'}
# Every reference to a context, also one passed whole to a function, as in
# toJSON(github); read in expressions whose quoted strings are blanked.
CONTEXT = re.compile(r'(?<![\w.-])(github|env|inputs|vars|needs|matrix|steps|job|jobs|runner'
                     r'|secrets|strategy)(?![\w-])')
# The GitHub-hosted image labels a job may name without being checked, in
# lower case. Any other label is checked as possibly self-hosted; add a hosted
# image here before a workflow uses it.
GITHUB_HOSTED = {
    'ubuntu-latest', 'ubuntu-slim', 'ubuntu-24.04', 'ubuntu-22.04', 'ubuntu-24.04-arm',
    'ubuntu-22.04-arm', 'windows-latest', 'windows-2025', 'windows-2022', 'windows-11-arm',
    'macos-latest', 'macos-15', 'macos-14',
}
# The exceptions of this repository to the rules, by (workflow, job, rule),
# each with its reason. Empty until the project records one; the guide says how.
EXCEPTIONS: dict[tuple[str, str, str], str] = {}


def strings(value):
    """Every string in a parsed YAML value, as written."""
    if isinstance(value, dict):
        for key, item in value.items():
            yield from strings(key)
            yield from strings(item)
    elif isinstance(value, list):
        for item in value:
            yield from strings(item)
    elif isinstance(value, str):
        yield value


def expression_parts(text):
    """The inside of each ${{ }} of a string, with every quoted string blanked.

    A quoted string ends at a single quote that is not doubled, so a "}}"
    inside one does not end the expression; an expression left open takes the
    rest of the string."""
    parts, index = [], 0
    while (start := text.find('${{', index)) >= 0:
        position, quoted, part = start + 3, False, []
        while position < len(text):
            character = text[position]
            if quoted:
                if character == "'" and text[position + 1:position + 2] == "'":
                    position += 1
                elif character == "'":
                    quoted = False
                    part.append("''")
            elif character == "'":
                quoted = True
            elif text.startswith('}}', position):
                break
            else:
                part.append(character)
            position += 1
        parts.append(''.join(part))
        index = position + 2
    return parts


def expressions(value):
    """The text inside every ${{ }} of a value, as one lower-case string.

    It is read from the strings as written, so a line break inside an
    expression stays a space; each quoted string is blanked so that a word
    inside one is not read as a context; and it is lower case because GitHub
    resolves context, property and function names regardless of case."""
    return ' '.join(part for text in strings(value) for part in expression_parts(text)).lower()


def normalized(condition):
    text = str(condition).strip()
    match = re.fullmatch(r'\$\{\{(.*)\}\}', text, re.S)
    return ' '.join((match[1] if match else text).split())


def gated_route(runs_on):
    """Whether runs-on is the gated route form: the gate decides where the job
    runs, the labels are literal, and the fallback is a GitHub-hosted image."""
    if not isinstance(runs_on, str):
        return False
    match = GATED_ROUTE.fullmatch(normalized(runs_on))
    if not match or match['hosted'].lower() not in GITHUB_HOSTED:
        return False
    try:
        labels = json.loads(match['labels'])
    except json.JSONDecodeError:
        return False
    return (isinstance(labels, list) and len(labels) > 1 and labels[0] == 'self-hosted'
            and all(isinstance(label, str) for label in labels))


def may_run_self_hosted(runs_on):
    """Whether a job may run on a self-hosted runner: unless its runs-on is one
    literal GitHub-hosted image label, in any case, it may. Labels match
    regardless of case, so this fails closed for SELF-HOSTED, a group, a
    custom label or an expression."""
    labels = runs_on if isinstance(runs_on, list) else [runs_on]
    return not (len(labels) == 1 and isinstance(labels[0], str)
                and labels[0].lower() in GITHUB_HOSTED)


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


def routing_problems(document, job, value=None, seen=()):
    """Why the runner of ``job`` could come from untrusted data; ``value`` is
    the expression to check, its runs-on by default."""
    problems = []
    text = expressions(job['runs-on'] if value is None else value)
    dispatch = triggers(document).get('workflow_dispatch') or {}
    for context in CONTEXT.findall(text):
        if context not in TRUSTED_ROUTING:
            problems.append(f'runs-on reads the {context} context')
    for name in re.findall(r'inputs\s*\.\s*([\w-]+)', text):
        choices = {key.lower(): item for key, item in (dispatch.get('inputs') or {}).items()}
        if (choices.get(name) or {}).get('type') != 'choice':
            problems.append(f'runs-on reads the input {name}, which is not a fixed choice')
    if (len(re.findall(r'(?<![\w.-])inputs(?![\w-])', text))
            != len(re.findall(r'(?<![\w.-])inputs\s*\.\s*[\w-]+', text))):
        problems.append('runs-on reads the inputs context whole or by index')
    if 'matrix' in CONTEXT.findall(text) and '${{' in json.dumps(job.get('strategy'), default=str):
        problems.append('runs-on reads a matrix built from an expression')
    problems += output_problems(document, job, text, seen)
    return problems


def output_problems(document, job, text, seen):
    """Trace each needs.<job>.outputs.<name> to the expression that sets it."""
    problems = []
    jobs = {key.lower(): item for key, item in (document.get('jobs') or {}).items()}
    needs = job.get('needs') or []
    needs = [str(item).lower() for item in ([needs] if isinstance(needs, str) else needs)]
    references = re.findall(r'(?<![\w.-])needs\s*\.\s*([\w-]+)\s*\.\s*outputs\s*\.\s*([\w-]+)',
                            text)
    if len(references) != len(re.findall(r'(?<![\w.-])needs(?![\w-])', text)):
        problems.append('runs-on reads a job output in a form that cannot be traced')
    for producer, name in references:
        outputs = {key.lower(): item for key, item in
                   ((jobs.get(producer) or {}).get('outputs') or {}).items()}
        output = outputs.get(name)
        if producer not in needs or output is None:
            problems.append(f'runs-on reads needs.{producer}.outputs.{name}, which is not '
                            'an output of a job it needs')
        elif (producer, name) in seen:
            problems.append(f'needs.{producer}.outputs.{name} refers to itself')
        else:
            problems += [f'needs.{producer}.outputs.{name}: {problem}' for problem in
                         routing_problems(document, jobs[producer], output,
                                          (*seen, (producer, name)))]
    return problems


def bracketed(text):
    """Whether text is one group in brackets, counting brackets outside quotes."""
    if not text.startswith('('):
        return False
    depth, quoted = 0, False
    for index, character in enumerate(text):
        if character == "'":
            quoted = not quoted
        elif not quoted and character in '()':
            depth += 1 if character == '(' else -1
            if depth == 0:
                return index == len(text) - 1
    return False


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
    if 'pull_request' in events and not gated_route(job.get('runs-on')):
        condition = normalized(job.get('if', ''))
        prefix = f'({PULL_REQUEST_GATE}) && '
        if condition != PULL_REQUEST_GATE and not (
                condition.startswith(prefix) and bracketed(condition[len(prefix):])):
            problems.append(('pull-request', 'the job does not start with the pull-request gate'))
    return problems


def access_problems(document, job):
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
    text = expressions([document.get('env'), job])
    for secret in sorted(set(re.findall(r'(?<![\w.-])secrets(?![\w-])(?:\s*\.\s*([\w-]+))?',
                                        text))):
        if secret != 'github_token':
            problems.append(('secret', f'uses the secret {secret}' if secret else
                             'reads the secrets context whole or by index'))
    if 'secrets' in job:
        problems.append(('secret', 'passes secrets to a reusable workflow'))
    return problems


def job_problems(document, job, branches):
    """The (rule, detail) pairs a self-hosted job breaks."""
    # A gated route reads only a repository variable and the gate's own
    # clauses, and names literal labels: its form is the routing check.
    routing = [] if gated_route(job.get('runs-on')) else routing_problems(document, job)
    return [*trigger_problems(document, job, branches),
            *(('routing', detail) for detail in routing),
            *access_problems(document, job)]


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


EXCEL_REFERENCE = re.compile(r'<!-- BEGIN excel-reference-workflow -->\n```yaml\n(.*?)```\n'
                             r'<!-- END excel-reference-workflow -->', re.S)


def excel_reference_workflow(text=None):
    """The reference Excel workflow of the guide, with each <pin> replaced by the pin
    the repository's workflows use for that action."""
    if text is None:
        text = (ROOT / GUIDE).read_text(encoding='utf-8')
    block = EXCEL_REFERENCE.search(text)
    assert block, 'the reference Excel workflow has lost its markers'
    pins: dict[str, str] = {}
    for path in sorted(WORKFLOWS.glob('*.yml')):
        for action, pin in re.findall(r'uses:\s*([\w.-]+/[\w.-]+)@([0-9a-f]{40})\b',
                                      path.read_text(encoding='utf-8')):
            pins.setdefault(action, pin)

    def pinned(match):
        assert match[1] in pins, f'no workflow pins {match[1]}'
        return f'{match[1]}@{pins[match[1]]}'

    return load_text(re.sub(r'([\w.-]+/[\w.-]+)@<pin>', pinned, block[1]))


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
        for runs_on in ('ubuntu-24.04', 'ubuntu-slim', ['Windows-Latest'], 'macos-15',
                        'UBUNTU-LATEST'):
            with self.subTest(runs_on=runs_on):
                document = compliant()
                document['on']['pull_request_target'] = None
                document['jobs']['excel']['runs-on'] = runs_on
                self.assertEqual(self.problems(document), [])

    def test_a_runner_group_or_a_routed_job_is_checked(self):
        for runs_on in ({'group': 'excel'}, '${{ vars.RUNNER }}', ['${{ vars.RUNNER }}'],
                        ['SELF-HOSTED', 'windows', 'x64', 'excel'], ['Self-Hosted'], 'excel',
                        ['ubuntu-24.04', 'excel'], 'ubuntu-24.04 ${{ vars.X }}', None,
                        'ubuntu-excel', 'windows-excel', 'macos-runner', ' ubuntu-24.04'):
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
        document['jobs']['excel']['if'] = f"${{{{ ({PULL_REQUEST_GATE}) && (vars.EXCEL == 'on') }}}}"
        self.assertEqual(self.problems(document), [])

    def test_a_further_condition_that_can_widen_the_gate_fails(self):
        for rest in ('false || true', "(vars.A == 'x') || true", '(a) && (b)',
                     "(vars.A == ')') || (true)", '(true', "(vars.A == '(') || true"):
            with self.subTest(rest=rest):
                document = compliant()
                document['jobs']['excel']['if'] = f'({PULL_REQUEST_GATE}) && {rest}'
                self.assertRule(document, 'pull-request')

    GATED = ("${{ contains(fromJSON('[\"HYBRID\"]'), vars.CI_RUNNER_PROFILE) && ("
             + PULL_REQUEST_GATE + ") && fromJSON('[\"self-hosted\",\"linux\"]') || "
             "'ubuntu-24.04' }}")

    def gated(self, runs_on):
        document = compliant()
        job = document['jobs']['excel']
        del job['if']
        job['runs-on'] = runs_on
        return document

    def test_a_gated_route_applies_the_gate_in_its_runs_on(self):
        self.assertEqual(self.problems(self.gated(self.GATED)), [])
        folded = self.GATED.replace(' && (', '\n&& (').replace(') && fromJSON', ')\n&& fromJSON')
        self.assertEqual(self.problems(self.gated(folded)), [])

    def test_a_route_that_weakens_or_bypasses_the_gate_fails(self):
        labels = "fromJSON('[\"self-hosted\",\"linux\"]')"
        cases = {
            'profile condition widened': self.GATED.replace(
                'vars.CI_RUNNER_PROFILE)', 'vars.CI_RUNNER_PROFILE) || true'),
            'profile condition on the event': self.GATED.replace(
                'vars.CI_RUNNER_PROFILE', 'github.event.pull_request.title'),
            'gate without the private clause': self.GATED.replace(
                ' && github.event.repository.private', ''),
            'gate without the bot clause': self.GATED.replace(
                " && github.event.pull_request.user.type != 'Bot'", ''),
            'labels from a variable': self.GATED.replace(labels, 'fromJSON(vars.LABELS)'),
            'labels not self-hosted first': self.GATED.replace('["self-hosted', '["linux2'),
            'fallback not GitHub-hosted': self.GATED.replace("'ubuntu-24.04'", "'k-ci'"),
            'no gate': self.GATED.replace(f' && ({PULL_REQUEST_GATE})', ''),
            'gate after an or': self.GATED.replace(' && (', ' || (', 1),
            'route after a bypass': self.GATED.replace(
                '${{ ', '${{ fromJSON(\'["self-hosted","linux"]\') || ', 1),
            'route before more text': self.GATED.replace(" }}", " || 'k-ci' }}"),
        }
        for name, runs_on in cases.items():
            with self.subTest(case=name):
                self.assertNotEqual(runs_on, self.GATED, name)
                problems = self.problems(self.gated(runs_on))
                self.assertTrue(any(': pull-request: ' in problem or ': routing: ' in problem
                                    for problem in problems), problems)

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
                        "${{ contains(toJSON(github), 'x') && 'self-hosted' || 'ubuntu-24.04' }}",
                        '${{ toJSON(inputs) }}', '${{ fromJSON(toJSON(env)).RUNNER }}',
                        '${{ GitHub.head_ref }}', '${{ Inputs.label }}', '${{\ngithub.head_ref\n}}',
                        '${{\n  inputs.label }}', "${{ '}}' && github.head_ref }}",
                        "${{ '' || '}}' && github.head_ref }}",
                        ['self-hosted', '${{ github.event.inputs.runner }}']):
            with self.subTest(runs_on=runs_on):
                document['jobs']['excel']['runs-on'] = runs_on
                self.assertRule(document, 'routing')

    def test_an_expression_is_read_to_its_own_closing_braces(self):
        self.assertEqual(expression_parts("a ${{ 'x}}' && b }} c ${{ d }}"), [" '' && b ", ' d '])
        self.assertEqual(expression_parts("${{ 'it''s' }}"), [" '' "])
        self.assertEqual(expression_parts('${{ open'), [' open'])
        self.assertEqual(expression_parts('no expression'), [])

    def test_routing_from_trusted_configuration_passes(self):
        for runs_on in ('${{ vars.EXCEL_RUNNER }}', '${{ VARS.EXCEL_RUNNER }}', '${{\nvars.X\n}}',
                        "${{ Inputs.Runner == 'hosted' && 'ubuntu-24.04' || 'self-hosted' }}",
                        "${{ vars.EXCEL == 'github' && 'self-hosted' || 'secrets' }}",
                        "${{ inputs.runner == 'hosted' && 'ubuntu-24.04' || 'self-hosted' }}"):
            with self.subTest(runs_on=runs_on):
                document = compliant()
                document['jobs']['excel']['runs-on'] = runs_on
                self.assertEqual(self.problems(document), [])

    def routed(self, outputs, needs=('route',)):
        document = compliant()
        document['jobs']['route'] = {'runs-on': 'ubuntu-slim', 'outputs': outputs,
                                     'permissions': {}, 'steps': [{'run': 'true'}]}
        document['jobs']['excel']['needs'] = list(needs)
        document['jobs']['excel']['runs-on'] = '${{ fromJSON(needs.route.outputs.labels) }}'
        return document

    def test_routing_from_an_output_computed_from_trusted_configuration_passes(self):
        for output in ('${{ vars.EXCEL_LABELS }}',
                       "${{ inputs.runner == 'hosted' && '[\"ubuntu-24.04\"]' || vars.EXCEL_LABELS }}"):
            with self.subTest(output=output):
                self.assertEqual(self.problems(self.routed({'labels': output})), [])
        document = self.routed({'labels': '${{ needs.pick.outputs.labels }}'})
        document['jobs']['pick'] = {'runs-on': 'ubuntu-slim', 'permissions': {},
                                    'outputs': {'labels': '${{ vars.EXCEL_LABELS }}'}}
        document['jobs']['route']['needs'] = 'pick'
        self.assertEqual(self.problems(document), [])

    def test_routing_from_an_output_of_untrusted_or_unknown_origin_fails(self):
        cases = {
            'branch name': self.routed({'labels': '${{ github.head_ref }}'}),
            'step output': self.routed({'labels': '${{ steps.pick.outputs.labels }}'}),
            'missing output': self.routed({'other': '${{ vars.X }}'}),
            'job not needed': self.routed({'labels': '${{ vars.X }}'}, needs=()),
            'self reference': self.routed({'labels': '${{ needs.route.outputs.labels }}'}),
        }
        indexed = self.routed({'labels': '${{ vars.X }}'})
        indexed['jobs']['excel']['runs-on'] = "${{ needs['route'].outputs.labels }}"
        cases['index form'] = indexed
        whole = self.routed({'labels': '${{ vars.X }}'})
        whole['jobs']['excel']['runs-on'] = '${{ fromJSON(toJSON(needs)).route.outputs.labels }}'
        cases['whole context'] = whole
        for case, document in cases.items():
            with self.subTest(case=case):
                self.assertRule(document, 'routing')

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

    def test_a_secret_in_the_workflow_environment_fails(self):
        document = compliant()
        document['env'] = {'APP_KEY': '${{ secrets.APP_KEY }}'}
        document['jobs']['excel']['env'] = {'APP_KEY': ''}
        self.assertRule(document, 'secret')

    def test_a_secret_other_than_the_job_token_fails(self):
        for value in ('${{ secrets.APP_KEY }}', "${{ secrets['APP_KEY'] }}", '${{ toJSON(secrets) }}',
                      "${{ format('{0}', secrets) }}", '${{ secrets.GITHUB_TOKEN_2 }}',
                      '${{ SECRETS.APP_KEY }}', '${{\nsecrets.APP_KEY\n}}', '${{\n\tSecrets.App_Key }}',
                      "${{ '}}' && secrets.APP_KEY }}", "${{ 'it''s }}' && secrets.APP_KEY }}",
                      "${{ secrets.GITHUB_TOKEN }} ${{ secrets.APP_KEY"):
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

    def test_every_runner_of_this_repository_is_a_listed_hosted_image(self):
        for name, document in workflows().items():
            for job_id, job in document['jobs'].items():
                if 'uses' not in job:
                    with self.subTest(workflow=name, job=job_id):
                        # A literal hosted image, or a gated route that falls
                        # back to one when no profile moves the job.
                        self.assertTrue(not may_run_self_hosted(job['runs-on'])
                                        or gated_route(job['runs-on']))

    def test_the_excel_reference_workflow_of_the_guide_meets_the_rules(self):
        document = excel_reference_workflow()
        self.assertEqual(security_problems({'excel-run.yml': document}, protected_branches(),
                                           {}), [])
        self.assertEqual(set(triggers(document)), {'workflow_dispatch'})
        self.assertEqual(document['permissions'], {})
        self.assertEqual(concurrency_problems('writer', document['concurrency']), [])
        (job,) = document['jobs'].values()
        allowlist = runner_routing.load()
        self.assertEqual(job['runs-on'], list(allowlist.classes['C']))
        self.assertEqual(job['permissions'], {'contents': 'read'})
        self.assertIsInstance(job['timeout-minutes'], int)
        steps = job['steps']
        self.assertTrue(steps[0]['uses'].startswith('actions/checkout@'))
        self.assertIs(steps[0]['with']['persist-credentials'], False)
        self.assertNotIn('clean', steps[0]['with'])
        run = next(index for index, step in enumerate(steps)
                   if '--unattended' in str(step.get('run')))
        self.assertIn('--lock "', steps[run]['run'])
        self.assertIn('--macro-timeout', steps[run]['run'])
        self.assertNotIn('if', steps[run])
        check = next(index for index, step in enumerate(steps)
                     if '--check-cleanup' in str(step.get('run')))
        self.assertLess(run, check)
        for step in steps[check:]:
            self.assertEqual(step.get('if'), '${{ always() }}')
        self.assertNotIn('upload-artifact', json.dumps(document))
        # Off unless a profile that uses self-hosted runners is set.
        for profile, runs in ((None, False), ('', False), ('GITHUB_HOSTED', False),
                              ('unknown', False), ('HYBRID', True), ('hybrid', True),
                              ('SELF_HOSTED_PREFERRED', True)):
            with self.subTest(profile=profile):
                context = runner_routing.event_context(allowlist.variable, profile,
                                                       'workflow_dispatch')
                self.assertIs(bool(runner_routing.evaluate(job['if'], context)), runs)

    def test_the_excel_reference_workflow_is_checked_as_written(self):
        guide = (ROOT / GUIDE).read_text(encoding='utf-8')
        block = EXCEL_REFERENCE.search(guide)
        assert block
        start = block.start()
        for old, new in (('persist-credentials: false', 'persist-credentials: true'),
                         ('contents: read', 'contents: write'),
                         ('  workflow_dispatch:\n', '  workflow_dispatch:\n  pull_request:\n')):
            with self.subTest(change=old):
                self.assertIn(old, block[1])
                changed = excel_reference_workflow(guide[:start] +
                                                   guide[start:].replace(old, new, 1))
                self.assertTrue(security_problems({'excel-run.yml': changed},
                                                  protected_branches(), {}))
        with self.assertRaises(AssertionError):
            excel_reference_workflow(guide.replace('actions/checkout@<pin>',
                                                   'actions/unknown-action@<pin>'))
        with self.assertRaises(AssertionError):
            excel_reference_workflow(guide.replace('<!-- END excel-reference-workflow -->', ''))

    def test_the_protected_branches_are_those_of_repository_integrity(self):
        branches = protected_branches()
        self.assertIn('release/**', branches)
        self.assertTrue((WORKFLOWS / 'repository-integrity.yml').is_file())
        self.assertEqual(len(branches), 2)


if __name__ == '__main__':
    unittest.main()
