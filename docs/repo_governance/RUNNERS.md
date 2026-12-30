# 🏃 Runner architecture

Every job of this repository runs on a GitHub-hosted runner, and a repository
created from the template needs no machine of its own. This guide is the
architecture for moving selected work to self-hosted runners later: the
classes of runner, the execution profiles that choose between them, the jobs
that may never move, the place of every job today, and the security rules
every self-hosted job must meet. The security rules are tested; the routing
mechanism and the availability rules are separate changes, and until they
exist the only profile is `GITHUB_HOSTED`.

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
| `HYBRID` | The jobs marked eligible in the table below run on class B or C when the event is trusted; every other job stays on class A or D. |
| `SELF_HOSTED_PREFERRED` | As `HYBRID`, and eligible jobs prefer a self-hosted runner for every trusted event, including scheduled ones. |

Rules that hold in every profile:

- The profile and the class of each job come from trusted configuration of
  the default branch, never from the event, a pull request's files or a
  free-text input.
- A required status check keeps its job name and reports in every profile. It
  never waits indefinitely for a self-hosted runner: a self-hosted runner can
  be offline, and GitHub does not move a queued job elsewhere. A required
  check may use a self-hosted runner only when a decision made before the job
  starts finds one available, and runs on its GitHub-hosted class otherwise;
  without that decision, it stays GitHub-hosted.
- A public repository runs no pull request on a self-hosted runner.
- A job that cannot run where it is routed fails; it never reports success
  without running.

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
| `repository-integrity.yml` | `repository-integrity` | `ubuntu-24.04` | D | B | The longest check and the largest saving; eligible only for pushes and for pull requests from this repository's own branches in a private repository, and, as the required check, only behind a decision that falls back to class D. |
| `scorecard.yml` | `visibility` | `ubuntu-slim` | A | — | Decides in seconds whether the analysis can run. |
| `scorecard.yml` | `analysis` | `ubuntu-24.04` | D | — | Fixed placement: publishes results with an identity token. |
| `settings-drift.yml` | `detect` | `ubuntu-slim` | A | — | A short read-only comparison. |
| `traffic-history.yml` | `collect` | `ubuntu-slim` | A | — | Writes the history branch with an app key. |
| `traffic-history.yml` | `alert` | `ubuntu-slim` | A | — | Writes issues. |
<!-- END job-placement -->

A repository that adds a job that needs Excel places it on class C, with a
row here, and keeps it off pull requests from forks and bots.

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
| A non-ephemeral runner keeps files or processes between jobs. | Clean checkouts, a temporary folder removed in an `always()` step, and, for Excel, only processes the job started are ended. |
| The job token is read from the runner's memory or disk. | It is read-only, expires when the job ends, and is not kept in the workspace. |
| Evidence with the computer name or local paths is published. | It stays off public artifacts, and the [distribution review](DISTRIBUTION.md) checks what is published. |
| A self-hosted runner is registered with a label that names a GitHub-hosted image, and a job meant for that image reaches it unchecked. | The host isolation rules forbid such labels; the runners and their labels are reviewed when one is registered. |
| The test misses a workflow form it does not know. | Any `runs-on` expression is checked as self-hosted, unknown events and contexts fail, and workflow changes are reviewed as code. |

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

## 🆕 In a new repository

A repository created from the template starts with the `GITHUB_HOSTED`
profile: classes A and D only, no runner to register and no configuration to
set. A self-hosted class is an explicit choice, made once the repository is
private and its trusted events are known, and it never moves a fixed
placement.
