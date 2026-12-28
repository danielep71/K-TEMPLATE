# 🏃 Runner architecture

Every job of this repository runs on a GitHub-hosted runner, and a repository
created from the template needs no machine of its own. This guide is the
architecture for moving selected work to self-hosted runners later: the
classes of runner, the execution profiles that choose between them, the jobs
that may never move, and the place of every job today. It describes a policy;
the routing mechanism, the security tests and the availability rules that
enforce it are separate changes, and until they exist the only profile is
`GITHUB_HOSTED`.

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
| `codeql.yml` | `availability` | `ubuntu-slim` | A | — | Decides in seconds whether the analysis can run. |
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
