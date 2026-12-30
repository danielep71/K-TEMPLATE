# 🏃 Runner architecture

Every job of this repository runs on a GitHub-hosted runner, and a repository
created from the template needs no machine of its own. This guide is the
architecture for moving selected work to self-hosted runners later: the
classes of runner, the execution profiles that choose between them, the jobs
that may never move, the place of every job today, and the security rules
every self-hosted job must meet, the routing that applies a profile, what
happens when a runner is unavailable, and the rules for Excel work. The
[deployment guide](../setup/SELF_HOSTED_RUNNERS.md) explains how to build
and maintain the runners themselves on a Windows computer.

## 🧱 Runner classes

| Class | Runner | Labels | What it is for | Billed by GitHub |
| --- | --- | --- | --- | --- |
| **A** GitHub-hosted lightweight | 1-CPU container | `ubuntu-slim` | Governance jobs that finish in seconds and need no Docker ([runner classes](CI_USAGE.md#-runner-classes)) | Yes, at the lowest Linux rate |
| **B** Self-hosted Linux | A Linux machine or virtual machine that I run | `[self-hosted, linux, x64, k-ci]` | Long Python checks and validation of a private repository, from trusted events only | No |
| **C** Self-hosted Windows with Excel | A Windows machine with 64-bit Excel | `[self-hosted, windows, x64, excel]` | Building the workbook from source, compiling the VBA and running it in Excel | No |
| **D** GitHub-hosted standard | 2-core virtual machine | `ubuntu-24.04` | The required check, analyses, release jobs, and everything that needs a fresh, isolated machine | Yes |

- Labels are matched as a set: a job runs on a runner that has all the labels
  it lists, and `self-hosted` comes first. The labels of class C match a
  Windows runner already registered with `self-hosted`, `windows` and
  `excel`; add `x64` to such a runner rather than drop it from the job.
- Class C runs only work that needs Excel. It never takes general-purpose
  checks, even when it is idle: it shares the interactive session in which
  Excel runs, and a second job there can break the first.
- No job needs Excel on Linux, and none will.

## 🎚️ Execution profiles

A profile is a policy over the classes, chosen per repository:

| Profile | Meaning |
| --- | --- |
| `GITHUB_HOSTED` | Every job on class A or D. The default, also when nothing is configured, and the only profile of a new repository. |
| `HYBRID` | The jobs the runner allowlist moves in `HYBRID` run on class B when the event is trusted; every other job stays on class A or D. No required check moves. |
| `SELF_HOSTED_PREFERRED` | As `HYBRID`, plus the jobs the allowlist moves in this profile only, among them the required check. |

Rules that hold in every profile:

- The profile and the class of each job come from trusted configuration of
  the default branch, never from the event, a pull request's files or a
  free-text input.
- A required status check keeps its job name and reports in every profile. A
  self-hosted runner can be offline, GitHub does not move a queued job
  elsewhere, and the job token cannot tell whether a runner is online
  ([Availability and recovery](#availability-and-recovery)). So in
  `GITHUB_HOSTED` and `HYBRID` a required check stays GitHub-hosted. Only
  `SELF_HOSTED_PREFERRED` may run one on a self-hosted runner, and an outage
  then holds every pull request until the manual recovery.
- A public repository runs no pull request on a self-hosted runner.
- A job that cannot run where it is routed fails; it never reports success
  without running.

### Setting the profile

The repository variable `CI_RUNNER_PROFILE` sets the profile; unset, it is
`GITHUB_HOSTED`. To change it, open **Settings > Secrets and variables >
Actions > Variables** and set `CI_RUNNER_PROFILE` to `HYBRID` or
`SELF_HOSTED_PREFERRED`; letter case does not matter. To go back to
`GITHUB_HOSTED`, delete the variable or set it to `GITHUB_HOSTED`: from the
next run, every job is GitHub-hosted, with no change to a file.

`.github/runner-classes.json` is the reviewed runner allowlist. It gives the
labels of each class, and each job that may move: from which class, to which,
and in which profiles. A listed job selects its runner with one `runs-on`
expression:

```yaml
runs-on: >-
  ${{ contains(fromJSON('["HYBRID","SELF_HOSTED_PREFERRED"]'), vars.CI_RUNNER_PROFILE)
  && (<the pull-request gate of the trust rule>)
  && fromJSON('["self-hosted","linux","x64","k-ci"]') || 'ubuntu-24.04' }}
```

- The expression reads only the variable and the event. With the variable
  unset, an unknown profile, a profile that does not move the job, or a pull
  request the trust rule refuses, it gives the job's GitHub-hosted label. The
  job still runs, so a required check is never skipped.
- The gate decides where the job runs, not whether it runs. The security test
  accepts it in this form in place of the job's `if`.
- No file is read when a workflow runs, so a pull request that edits the
  allowlist does not change the routing of its own run. A pull request still
  runs its own workflow files: a writer can change a job's routing in one, as
  with any workflow change, and the gate keeps forks, bots and every pull
  request of a public repository off self-hosted runners.
- The first step of a listed job, **Record the runner class**, writes the
  profile, the class and the reason to the job summary.
- Class C is never routed. Excel work never runs GitHub-hosted, so an Excel
  job names its labels literally.
- `tests/test_runner_routing.py` fails when the allowlist is not valid, or
  when a listed job's `runs-on` or first step differs from what
  `python tools/runner_routing.py --show` prints. A broken allowlist fails
  Repository integrity; it never falls back.

To let another job move, add its entry to the allowlist, copy into the job the
`runs-on` and the first step that `python tools/runner_routing.py --show`
prints, list the job's permissions, and set its **May move to** cell in the
placement table below.

<a id="fixed-placements"></a>

## 📌 Fixed placements

These jobs stay on GitHub-hosted runners in every profile:

| Jobs | Why |
| --- | --- |
| Every release job: verify, build, attest, draft | The release is verified, built and attested on a fresh machine that I do not control, so that its evidence does not depend on the state of my own. The attestation describes that build, and two of the jobs hold write permissions. |
| The CodeQL analyses | A security analysis that uploads its results with a write permission, and that runs the code of pull requests. |
| The Scorecard analysis | It publishes its results to an external service with an identity token. |
| Every job of a pull request from a fork or from Dependabot | Its code has not been reviewed: it must not run on a machine that holds anything else. |
| Every job with a write permission or a secret | A persistent machine keeps what a job leaves behind; a token or key must not reach one. |
| The required check, **Repository integrity**, on pull requests of a public repository | A pull request of a public repository may come from anyone. |

## 🗺️ Job placement

One row per job of every workflow in `.github/workflows/`. *Runner today* is
the label in the workflow; *May move to* is the class an eligible job may use
in the `HYBRID` and `SELF_HOSTED_PREFERRED` profiles, or `—` when it stays
where it is. `tests/test_workflow_controls.py` fails when a job has no row,
when a row names a job that does not exist, or when *Runner today* differs
from the workflow.

<!-- BEGIN job-placement -->
| Workflow | Job | Runner today | Class | May move to | Reason |
| --- | --- | --- | --- | --- | --- |
| `closing-keywords.yml` | `check` | `ubuntu-slim` | A | — | Reads pull-request metadata in seconds; class A is already the cheapest place. |
| `codeql.yml` | `availability` | `ubuntu-slim` | A | — | Decides in seconds whether the analysis can run and, on a pull request, which languages it changes. |
| `codeql.yml` | `analyze` | `ubuntu-24.04` | D | — | Fixed placement: security analysis with a write permission. |
| `codeql.yml` | `analyze-pr` | `ubuntu-24.04` | D | — | Fixed placement: runs the code of pull requests. |
| `issue-triage.yml` | `audit` | `ubuntu-slim` | A | — | Reads issues in seconds; runs on issue events, which anyone with access can start. |
| `labels-drift.yml` | `detect` | `ubuntu-slim` | A | — | A short read-only comparison. |
| `labels-sync.yml` | `reconcile` | `ubuntu-slim` | A | — | Writes labels. |
| `link-check.yml` | `external` | `ubuntu-slim` | A | — | Requests external hosts; on a GitHub-hosted runner, those requests never leave from my machine. |
| `minimum-python.yml` | `minimum-python` | `ubuntu-24.04` | D | B | The full checks on the oldest supported Python; eligible only for pushes and for pull requests from this repository's own branches in a private repository. |
| `pr-milestones.yml` | `reconcile` | `ubuntu-slim` | A | — | Writes pull requests. |
| `pr-milestones.yml` | `watch` | `ubuntu-slim` | A | — | A short read-only check of the scheduled scan. |
| `release.yml` | `verify` | `ubuntu-24.04` | D | — | Fixed placement: release. |
| `release.yml` | `build` | `ubuntu-24.04` | D | — | Fixed placement: release. |
| `release.yml` | `attest` | `ubuntu-24.04` | D | — | Fixed placement: release, with a write permission. |
| `release.yml` | `draft` | `ubuntu-24.04` | D | — | Fixed placement: release, with a write permission. |
| `repository-integrity.yml` | `repository-integrity` | `ubuntu-24.04` | D | B | The longest check and the largest saving; eligible only for pushes and for pull requests from this repository's own branches in a private repository. As the required check, it moves only in `SELF_HOSTED_PREFERRED`, where an outage holds pull requests until the manual recovery. |
| `scorecard.yml` | `visibility` | `ubuntu-slim` | A | — | Decides in seconds whether the analysis can run. |
| `scorecard.yml` | `analysis` | `ubuntu-24.04` | D | — | Fixed placement: publishes results with an identity token. |
| `settings-drift.yml` | `detect` | `ubuntu-slim` | A | — | A short read-only comparison. |
| `traffic-history.yml` | `collect` | `ubuntu-slim` | A | — | Writes the history branch with an app key. |
| `traffic-history.yml` | `alert` | `ubuntu-slim` | A | — | Writes issues. |
<!-- END job-placement -->

A repository that adds a job that needs Excel places it on class C, with a
row here, keeps it off pull requests from forks and bots, and follows
[Excel on a self-hosted runner](#excel-on-a-self-hosted-runner).

## 🔒 Self-hosted security

A persistent self-hosted runner runs the code of the commit it checks out,
with the rights of its local account, on a machine I also use. These rules
apply to every job that may run on one: every job whose `runs-on` is not a
single GitHub-hosted image label listed in `GITHUB_HOSTED` in the test, such
as `ubuntu-24.04`, so also one that names `self-hosted` in any case, a runner
group, a custom label or an expression. Add a hosted image to that list before
a workflow uses it.
`tests/test_runner_security.py` checks every workflow against them; a form it
does not recognise fails. It reads each expression as written, also across
lines, to its own closing braces outside quoted strings, and matches context
and property names regardless of case, as GitHub does.

### Trust rule

A self-hosted job runs only for an event whose code a writer of the
repository chose:

| Event | Why it is trusted |
| --- | --- |
| `push` to the branches Repository integrity checks on push: the default branch and the release branches | They change only through reviewed pull requests or my own pushes. The workflow lists its branches, and nothing else, not tags. |
| `workflow_dispatch` | GitHub lets only people with write access start it. |
| `schedule` | It runs the default branch. |
| `pull_request`, behind the gate below | It runs the head of a branch of this repository, opened by a person, in a private repository. |

Every other event is refused, among them `pull_request_target`,
`workflow_run`, `issue_comment`, `workflow_call`, `merge_group` and the review
events. They run with the base repository's rights, start from text anyone can
write, or run code the workflow cannot see.

Every self-hosted job of a workflow started by `pull_request` begins its `if`
with this gate. A further condition may follow it only as `(gate) && (...)`:
one group in brackets, so that no `||` can widen the gate:

```yaml
if: >-
  github.event_name != 'pull_request' ||
  (github.event.pull_request.head.repo.full_name == github.repository &&
  github.event.pull_request.user.type != 'Bot' &&
  github.event.repository.private)
```

- The head repository clause keeps out forks: their code is not reviewed.
- The bot clause keeps out Dependabot and other apps: their pull requests
  change dependencies that have not yet been reviewed.
- The private clause keeps every pull request of a public repository off the
  runner, because anyone can open one. A repository that becomes public stops
  running pull requests there without a change to the workflow.

### Routing

The runner of a self-hosted job comes from trusted configuration: a literal
label list, a repository variable (`vars`), the output of a job it needs, a
`workflow_dispatch` input of type `choice`, a literal matrix, or the output
of a job it needs when that output is itself computed from these sources; the
test follows each such output to the expression that sets it. It never comes
from the event payload, a branch name, an environment variable, a step output
or a free-text input, which a pull request or its author can set, nor from a
context passed whole to a function, as `toJSON(github)` does. An output
set by a step cannot be followed and fails, unless an exception records why
the step can be trusted.

### Least privilege

- The job lists its permissions, and each is `read` or `none`. A job that
  needs to write runs on a GitHub-hosted runner.
- Every checkout sets `persist-credentials: false`, so the job token does not
  stay in the workspace's Git configuration.
- No secret reaches the job other than its own `GITHUB_TOKEN`, neither in the
  job nor in the workflow's `env`, which every job inherits, and neither one
  by one nor as the whole `secrets` context; the job
  passes no secrets to a reusable workflow.

### No persistence

- Every checkout keeps `clean: true`, the default, so the workspace starts
  from the commit and not from what the last job left.
- A job writes its temporary files to a folder of its own and removes it in a
  step that runs `always()`.
- No writable cache is shared between repositories or trust levels.
- Evidence that names the computer or local paths stays on the computer,
  outside the workspace, and is never uploaded as an artifact of a public
  repository.

### Host isolation

These requirements are set on the computer; no test can see them:

- The runner service runs under a dedicated local account without
  administrator rights.
- That account cannot read personal folders, mapped drives or network shares.
- Outbound network access is limited to GitHub and the package registries
  the workflows use.
- No self-hosted runner carries a label that names a GitHub-hosted image,
  such as `ubuntu-24.04`, so that a job routed to a hosted image never reaches
  it.
- A class B runner is ephemeral where possible: registered with `--ephemeral`
  or as a just-in-time runner, so that it takes one job and is then removed.

### Private repositories

A private repository applies the same rules. Before it enables a self-hosted
class, it records in its profile who has write access and that forks are
disabled, so that the trust rule above holds.

### Exceptions

A rule that blocks a legitimate job is lifted for that job only, by an entry
in `EXCEPTIONS` in `tests/test_runner_security.py`: the key is the workflow
file, the job and the rule (`trigger`, `push`, `pull-request`, `routing`,
`permissions`, `checkout` or `secret`), and the value is the reason. The test
fails for an entry without a reason or for a job that does not exist. An
exception never moves a [fixed placement](#fixed-placements). `EXCEPTIONS`
is empty until the project records one.

### Residual risks

| Risk | Compensating control |
| --- | --- |
| A person with write access pushes harmful code to a branch and runs it through a pull request or a dispatch. | Write access is given only to people I trust; the runner's account has no administrator rights and no access to personal data; a class B runner is ephemeral. |
| A pinned action or a hash-locked package is compromised upstream. | Actions are pinned to commit SHAs and packages are installed from hashes, so a change reaches the runner only through a reviewed update; the runner's account limits the damage. |
| A non-ephemeral runner keeps files or processes between jobs. | Clean checkouts, a temporary folder removed in an `always()` step, and, for Excel, only processes the job started are ended, and a leftover Excel is reported to the next job ([Excel on a self-hosted runner](#excel-on-a-self-hosted-runner)). |
| The job token is read from the runner's memory or disk. | It is read-only, expires when the job ends, and is not kept in the workspace. |
| Evidence with the computer name or local paths is published. | It stays off public artifacts, and the [distribution review](DISTRIBUTION.md) checks what is published. |
| A self-hosted runner is registered with a label that names a GitHub-hosted image, and a job meant for that image reaches it unchecked. | The host isolation rules forbid such labels; the runners and their labels are reviewed when one is registered. |
| The test misses a workflow form it does not know. | Any `runs-on` expression is checked as self-hosted, unknown events and contexts fail, and workflow changes are reviewed as code. |

<a id="excel-on-a-self-hosted-runner"></a>

## 📊 Excel on a self-hosted runner

A class C job drives Excel on a Windows computer I also use. An unattended
Excel can hang on a dialog, collide with another Excel job, or, while it
cleans up, end an Excel that someone opened by hand. A class C job therefore
runs Excel only through `tools/devbuild/excel_run.py --unattended --lock
<file>`, under these rules. The *Check on the computer* column is what a
person verifies when a runner is set up, because no test can see it.

| Rule | How it holds | Check on the computer |
| --- | --- | --- |
| A Windows session of its own | The runner runs as a dedicated local account, signed in to its own interactive session: Excel automation needs a desktop, and a service has none. Excel never runs in my own session. | The runner starts at sign-in of its own account, not as a service and never under my account; Task Manager > Users shows that account with its own session. |
| One Excel job at a time on the computer | `--lock` takes an operating-system lock on a file before Excel starts, and holds it until the command ends. The system releases it when the process ends, also after a cancelled or crashed job, so no lock is ever taken over by guesswork. The command waits up to `--lock-timeout` seconds (1800 by default), inside the job's `timeout-minutes`; the time the job waited in the queue does not count. | Every Excel job of every repository on the computer names the same lock file, and the runner's account can create it. The reference workflow below uses `%ProgramData%\k-ci\excel.lock`. |
| A workbook folder of the job's own | The command builds the workbook under `test-results\build\` of the job's own checkout, which `clean: true` resets, and writes its evidence under `test-results\`. It opens the workbook read-only in an Excel instance of its own, and never saves it. With the lock, no other Excel job opens it. | The runner's work folder is not a folder with my workbooks, and the runner's account cannot read my folders. |
| Only the job's own Excel is ended | The command records the process id and start time of the Excel instance it starts. Its cleanup and its watchdog end a process only while both match, so an Excel with another start time, even under the same id, is left alone. It never ends an `EXCEL.EXE` by name: it counts the Excel processes it did not start and reports them (`excel-others:`). | None: after a run, any Excel opened by hand is still open. |
| A watchdog for dialogs and hangs | `--macro-timeout` limits each entry point and `--timeout` the whole run. Past either, the command records which visible dialog the instance showed, ends that instance only, and records why. The run then ends `EXECUTION_TIMEOUT`. `DisplayAlerts` is off in that instance. | Excel's first-run dialogs (activation, privacy, what is new) are closed once, by opening Excel by hand as the runner's account. Otherwise they stop every run. |
| Macros run without a person | Nobody can click **Enable Content**. `--unattended` waits only 10 seconds for the macros, then fails and says why. It changes no Excel setting. | The runner's work folder and its subfolders are an Excel trusted location of the runner's account, and of no other account. Where a policy forbids trusted locations, Excel work cannot run unattended: record the run by hand ([INSTALLATION.md](../../INSTALLATION.md#-recording-an-excel-run)). |
| Two outcomes, reported apart | The run step ends with the test result. The command writes the cleanup result to `<evidence folder>-cleanup.txt`, and a step that runs `always()`, `excel_run.py --check-cleanup`, fails when the job's Excel may still be running, even when the tests passed. | None. |
| Recovery after a failed or cancelled job | A job that could not end its Excel, or ended without releasing the lock, leaves that in the lock's owner record (`<lock>.owner.json`), with the Excel's process id and start time. The next job reports it and whether that Excel still runs, and ends nothing. | When a run reports a leftover Excel, sign in to the runner's session and close that Excel by hand. |
| Excel's state is not carried over | Each job starts its own Excel instance and quits it. Settings of the instance, such as `DisplayAlerts`, end with it. The example suite restores the calculation mode and screen updating that it changes, and the command writes no Excel option. A project macro that changes a setting Excel keeps between sessions restores it. | None. |

### Reference workflow

A repository that adds Excel work can start from this workflow. As written,
it runs only when I start it by hand, and only in a profile that uses
self-hosted runners. `tests/test_runner_security.py` checks it against the
rules above, with `<pin>` replaced by the pin of the same action in the
repository's workflows. Use that pin when you copy it.

<!-- BEGIN excel-reference-workflow -->
```yaml
name: Excel run
on:
  workflow_dispatch:
permissions: {}
concurrency:
  group: excel-run-${{ github.ref }}
  cancel-in-progress: false
jobs:
  excel-run:
    name: Excel run
    # Off unless the profile uses self-hosted runners.
    if: ${{ contains(fromJSON('["HYBRID","SELF_HOSTED_PREFERRED"]'), vars.CI_RUNNER_PROFILE) }}
    runs-on: [self-hosted, windows, x64, excel]
    permissions:
      contents: read
    timeout-minutes: 90
    steps:
      - name: Check out the commit
        uses: actions/checkout@<pin>
        with:
          persist-credentials: false
      - name: Run the certification in Excel
        shell: powershell
        run: >-
          python tools/devbuild/excel_run.py --unattended
          --lock "$env:ProgramData\k-ci\excel.lock" --lock-timeout 1800
          --macro-timeout 300 --timeout 900 --operator "self-hosted runner"
      - name: Check the Excel cleanup
        if: ${{ always() }}
        shell: powershell
        run: python tools/devbuild/excel_run.py --check-cleanup
      - name: Remove the job's files
        if: ${{ always() }}
        shell: powershell
        run: if (Test-Path test-results) { Remove-Item -Recurse -Force test-results }
```
<!-- END excel-reference-workflow -->

It uploads no artifact: `host.txt` names the runner's Excel and Windows,
which stay off a public repository. The run's log holds the report.

<a id="availability-and-recovery"></a>

## 🩺 Availability and recovery

A self-hosted runner can be offline, busy, misconfigured, or fail during a
job, and GitHub keeps a job that waits for it queued for up to 24 hours.
These rules keep that from blocking the repository.

### What the job token can see

The REST endpoint that lists a repository's runners and their online state
needs the repository's administration permission, which no job token can
have. A run on 2026-12-30 called it with the job token, holding
`actions: read` and `contents: read`. The answer was HTTP 403:

> Resource not accessible by integration

No job can therefore learn whether a runner is online without a token with
administration rights, and this design adds none.

As a consequence:

- **No automatic fallback on the runner's state.** A decision made before a
  job starts knows the profile, the trust rule and the workload, never the
  runner's state, which is always `unknown` in a real run.
- **Recovery is manual** when a runner is down; see **Manual recovery** below.
- **A required check never waits** for a self-hosted runner in `GITHUB_HOSTED`
  and `HYBRID`.

### The decision before a job starts

The [profile expression](#setting-the-profile) needs no job of its own. A
workflow that needs a decision the expression cannot make, such as an opt-in
fallback, runs `tools/runner_decision.py`
once, in a small job on class A, and gives its `runner` output to the work
job (`runs-on: ${{ fromJSON(needs.<decision>.outputs.runner) }}`). One
decision per run means no workload runs twice. It decides in this order:

1. Excel work (class C) is never eligible for a GitHub-hosted runner.
2. A profile or runner state it does not recognise is an unreadable decision.
   Eligible work runs on class D; other work does not run.
3. An event the [trust rule](#trust-rule) refuses runs on class D if
   eligible, and otherwise does not run.
4. In `GITHUB_HOSTED`, also when no profile is set, eligible work runs on
   class D and other work does not run.
5. In `HYBRID`, a required check runs on class D if eligible, and otherwise
   does not run.
6. A runner known to be online takes the work.
7. With the fallback on (`--fallback true`, off by default), eligible work runs
   on class D whenever the runner is not known to be online. Because the state
   is always `unknown` in a real run, the fallback then runs that work
   GitHub-hosted every time. Leave it off unless that is the intent.
8. Otherwise the work waits for its self-hosted runner.

Every path writes one line to the job summary with the class chosen and the
reason. A path that does not run fails the decision job, and GitHub then
skips the work job. A fallback names the class D minutes
it adds, which **Actions usage** counts in the GitHub-hosted classes. A job
routed this way takes its runner from a step output, so it needs an entry in
the [exceptions](#exceptions) of the security test, with the reason.

GitHub reports a skipped job as successful, and a skipped job satisfies a
required check. So the routed work job never carries a required check's
name. The required check is a result job instead:

- it runs on a GitHub-hosted label;
- it needs the decision job and the work job;
- its condition is exactly `always()` or `!cancelled()`, never combined with
  another condition, and it has no `continue-on-error`;
- its result step is the one below, unchanged: a step with no condition and
  no `continue-on-error`, which fails unless the result of each job it needs
  is `success`.

```yaml
result:
  name: Repository integrity
  needs: [decide, checks]
  if: always()
  runs-on: ubuntu-slim
  steps:
    - env:
        RESULTS: ${{ join(needs.*.result, ' ') }}
      run: for result in $RESULTS; do test "$result" = success; done
```

### Cases

| Case | What the run shows | Required check affected | Recovery | Fallback |
| --- | --- | --- | --- | --- |
| Online and free | The job starts at once. | No | None needed. | Not needed. |
| Busy | The job waits in the queue while the runner finishes another job. | No in `GITHUB_HOSTED` and `HYBRID`; in `SELF_HOSTED_PREFERRED` it waits too | Wait, or add a runner with the same labels. | None automatic: the state cannot be read. |
| Offline briefly | The job waits, then starts when the computer wakes or the service restarts. | As for busy | Bring the computer or service back; the job then starts by itself. | None automatic. |
| Offline for long | The job stays queued and fails after 24 hours. | As for busy | Manual recovery below. | Manual: set the profile to `GITHUB_HOSTED` and run eligible work again. Excel work waits for its runner. |
| Configuration missing | No runner has every label, so the job waits as if offline. An unknown profile runs the job GitHub-hosted, and its summary says the profile is not recognised. | As for busy | Correct the labels, or the `CI_RUNNER_PROFILE` variable, then run the job again. | Unknown profile: GitHub-hosted. Unreadable decision of the decision tool: eligible work runs on class D, other work fails. |
| Operating system incompatible | The job starts and fails at its first step that needs another system. | No in `GITHUB_HOSTED` and `HYBRID` | Fix the runner's labels so that the job no longer matches it, then run again. | None: a failure is never turned into success. |
| Software missing | The job starts and fails at the step that needs the tool. | No in `GITHUB_HOSTED` and `HYBRID` | Install the tool on the runner, or record that the job needs it, then run again. | None: a failure is never turned into success. |
| Failure during the job | The job fails. If the runner was lost, GitHub reports that it lost communication with it. | No in `GITHUB_HOSTED` and `HYBRID` | Run the failed jobs again once. If it fails again, treat it as a test failure. Report a cleanup failure apart from the test result. | None: a failure is never turned into success. |

### Manual recovery

When a self-hosted runner is down and work waits for it:

1. Read the queued job's labels in its run, and check the runner in
   **Settings > Actions > Runners**. That page needs administration rights,
   which only a person has here.
2. If the runner can come back soon, restart the computer or the runner
   service. Queued jobs then start by themselves.
3. Otherwise, set the repository variable `CI_RUNNER_PROFILE` to `GITHUB_HOSTED`,
   cancel the waiting run, and run it again. Eligible work then runs on a
   GitHub-hosted runner. Excel work does not run, and its check stays failed
   until its runner is back.
4. Once the runner is back, restore the previous profile.

`tests/test_runner_availability.py` checks the decision on every path with a
simulated runner state: online, offline, busy and unknown, eligible and
non-eligible work, an unreadable decision, and the fallback on and off. It
also fails when a required check of the repository's rulesets runs on
anything but one GitHub-hosted image label, or continues on error. When a
required check needs other jobs, it also fails unless the check's condition
and result step have the form above.

## 📚 GitHub behaviour this design relies on

Read in the official documentation on 2026-12-28; check it again before
changing a rule that depends on it.

| Behaviour | Source |
| --- | --- |
| A job waits for a matching self-hosted runner until one comes online, and fails after 24 hours in the queue. Nothing moves it to a GitHub-hosted runner. | [Self-hosted runners reference](https://docs.github.com/en/actions/reference/runners/self-hosted-runners), [Actions limits](https://docs.github.com/en/actions/reference/limits) |
| The documentation does not say that `timeout-minutes` covers the time a job waits in the queue: treat it as covering execution only. | [Workflow syntax](https://docs.github.com/en/actions/reference/workflows-and-actions/workflow-syntax) |
| A job with several labels runs on a runner that has all of them; `self-hosted` is listed first. | [Workflow syntax](https://docs.github.com/en/actions/reference/workflows-and-actions/workflow-syntax) |
| A runner of a personal account's repository serves that repository only; runner groups belong to organizations. | [Self-hosted runners](https://docs.github.com/en/actions/concepts/runners/self-hosted-runners), [Adding runners](https://docs.github.com/en/actions/how-tos/manage-runners/self-hosted-runners/add-runners) |
| Self-hosted runners should almost never be used for public repositories, because anyone can open a pull request. | [Secure use](https://docs.github.com/en/actions/reference/security/secure-use) |
| An ephemeral or just-in-time runner takes one job and is then removed. | [Self-hosted runners reference](https://docs.github.com/en/actions/reference/runners/self-hosted-runners) |
| Self-hosted minutes are free and do not reduce the included usage; GitHub-hosted minutes are rounded up per job. | [Actions billing](https://docs.github.com/en/billing/concepts/product-billing/github-actions), [Runner pricing](https://docs.github.com/en/billing/reference/actions-runner-pricing) |
| `ubuntu-slim` is an unprivileged container with 1 CPU and a 15-minute job timeout, in public and private repositories. | [GitHub-hosted runners](https://docs.github.com/en/actions/reference/runners/github-hosted-runners) |
| Listing a repository's self-hosted runners needs the administration permission; the job token has no such permission. Read on 2026-12-30. | [Self-hosted runners REST API](https://docs.github.com/en/rest/actions/self-hosted-runners), [Job token permissions](https://docs.github.com/en/actions/reference/authentication/workflow-syntax-for-github-actions#permissions) |

## 🆕 In a new repository

A repository created from the template starts with the `GITHUB_HOSTED`
profile, with `CI_RUNNER_PROFILE` unset: classes A and D only, no runner to
register and no configuration to set. A self-hosted class is an explicit choice, made once the repository is
private and its trusted events are known, and it never moves a fixed
placement.
