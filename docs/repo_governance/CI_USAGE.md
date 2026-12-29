# 📊 Actions usage report

`tools/ci_usage.py` measures what each GitHub Actions workflow of the
repository consumes: runs, jobs, billed minutes, cancelled and redundant work,
runner classes, list cost and artifact storage. It is read-only: every request
it makes is a `GET`, and it writes its report to local files only. Use it
before changing a workflow to save minutes, and again afterwards to show the
change.

## ▶️ Running the report

The report needs Python 3.11+ and a token that can read the repository's
Actions data (`actions: read` and `contents: read`). With your GitHub CLI
login:

```sh
GITHUB_TOKEN="$(gh auth token)" python tools/ci_usage.py --repository OWNER/REPOSITORY --since 2026-12-01 --export test-results/ci-usage/export.json
```

`--since` and `--until` name the first and last day of the runs to read, in
UTC; `--until` defaults to today. The report goes to
`test-results/ci-usage/`, or to the folder `--output-dir` names:

| File | Content |
| --- | --- |
| `report.json` | Every figure, per workflow and in total, with the price source |
| `workflows.csv` | One row per workflow, for a spreadsheet |
| `classes.csv` | One row per runner class |
| `summary.md` | The Markdown summary that the command also prints |

`--export FILE` also keeps the data it read, so that the report can be made
again offline with `--input FILE`, for example with another price table. To
show a change, compare a new report with an earlier `report.json`:

```sh
python tools/ci_usage.py --input test-results/ci-usage/export.json --compare before/report.json
```

The comparison lists, per workflow, the billed minutes, runs and cancelled
minutes before and after, and the billed minutes per day, so that windows of
different lengths can be compared. Activity differs between windows: compare
windows of similar length and work, and say how they differ.

A long window means one request per run for its jobs; `--workers` sets how
many run in parallel (default 4). The runs endpoint returns at most 1,000
results per query, so the report reads a week at a time and splits any window
that holds more. A list that returns fewer items than it announced fails the
report instead of producing a partial total.

## 📐 What the figures mean

- **Billed minutes**: for each job that a runner picked up, its duration
  rounded up to the whole minute, as
  [GitHub bills them](https://docs.github.com/en/billing/reference/actions-runner-pricing).
  A job cancelled before a runner was assigned, a skipped job and a run that
  created no job cost nothing; the report counts them in their own columns,
  because they show triggers that did no work.
- **Unfinished runs**: a window that ends today can hold runs that are still
  queued or running. Their finished jobs are counted and their unfinished jobs
  are not, they are left out of the median and P95, and the summary marks the
  report **Provisional**. Read the window again once they have ended.
- **Rounding**: the share of the billed minutes that is rounding, 1 minus the
  exact job time divided by the billed minutes. A high share means many short
  jobs, each billed a full minute.
- **Median and P95**: the job time of a run, summed over its jobs.
- **Cancelled minutes**: the billed minutes of jobs that a runner picked up and
  that were then cancelled.
- **List cost**: billed minutes per runner class times the per-minute prices of
  `tools/ci_prices.json`, which names its source and the date it was read.
  Standard GitHub-hosted runners are free in public repositories; the report
  says so, and the list cost then shows what the same usage would cost in a
  private repository. Minutes on a runner with no known price class, such as a
  larger runner, are reported and left out of the cost. Pass `--prices FILE`
  for another table.
- **Failed minutes**: the billed minutes of jobs that ended in failure.
- **Queue time**: how long a job that a runner picked up waited for it, from
  the time the job was created to the time it started. The report gives the
  P50, P95 and longest wait per workflow and per runner class. A job with no
  recorded creation time, as in an export written before the report read it,
  is counted apart and left out of the queue figures instead of being counted
  as no wait.
- **Runner class**: each job is placed in a class of the
  [runner architecture](RUNNERS.md) from its labels, regardless of case:

  | Labels | Class |
  | --- | --- |
  | `ubuntu-slim` | A |
  | Another GitHub-hosted image, such as `ubuntu-24.04` or `windows-2025` | D |
  | `self-hosted` and `linux` | B |
  | `self-hosted` and `excel` | C |
  | Anything else, such as a larger runner or a self-hosted runner without `linux` or `excel` | unknown |

  Per class the report gives the jobs, execution minutes, queue time, failed
  and cancelled minutes, and, for the GitHub-hosted classes A and D, the
  minutes GitHub bills and their list cost. Self-hosted minutes are not
  billed by GitHub. For class B the **avoided cost** is the list cost the
  same minutes would have had on the GitHub-hosted runner it replaces,
  named by `hosted_equivalent` in `tools/ci_prices.json`. Class C has no
  avoided cost: no GitHub-hosted runner has Excel, so its work could not run
  there at any price. Unknown minutes are counted and never priced.
- **Artifacts**: the artifacts as listed when the report was read, grouped by
  name with run numbers and commit SHAs removed, with their size and
  retention.

## 🚫 What it cannot see

- The account's bill, included usage and discounts: they are on the billing
  page of the account, not in the repository's API.
- Actions cache usage and storage already accrued by artifacts that were
  deleted.
- Runs older than the API keeps, and runs of workflows that were deleted
  with their history.

<a id="runner-classes"></a>

## 🏃 Runner classes

GitHub bills each job at least one minute, and a short job on the 2-core
`ubuntu-24.04` runner costs three times as much per minute as on the 1-CPU
[`ubuntu-slim`](https://docs.github.com/en/actions/reference/runners/github-hosted-runners)
runner. `ubuntu-slim` is a container, not a virtual machine: it runs
unprivileged, without Docker, with 5 GB of memory and a 15-minute job
timeout, and with a smaller set of tools, among them `git`, `curl`, `gh`,
`jq`, Python 3 and Node.js.

The governance jobs, such as Closing keywords, Issue triage and the label,
link, milestone and settings checks, and the availability checks of CodeQL
and OpenSSF Scorecard run on `ubuntu-slim`; `SLIM_JOBS` in
`tests/test_workflow_controls.py` lists them. Each finishes in seconds and
sets a timeout of 15 minutes or less. Repository integrity, Minimum Python, the CodeQL and Scorecard
analyses and every release job stay on `ubuntu-24.04`: they run the full
checks, build or attest, and need the virtual machine's resources.
The [runner architecture](RUNNERS.md) places every job in a runner class,
including the self-hosted ones a private repository may add.
`tests/test_workflow_controls.py` fails when any other job uses
`ubuntu-slim`, when a listed job leaves it, or when a job on it sets a longer
timeout.

## 🔀 Concurrency

Each workflow belongs to one family, and each family has one rule for its
`concurrency` block:

| Family | Rule | Why |
| --- | --- | --- |
| Pull-request checks: Closing keywords | A newer run of the same pull request cancels the one it supersedes. | The superseded commit, title or body no longer counts. |
| Pull-request checks with evidence: Repository integrity, Minimum Python | As above for a pull request; each push or manual run has a group of its own and is never cancelled nor queued. | The push run is the record of its commit; the release verification reads that of Repository integrity. |
| Writers: Issue triage, Sync issue labels, Keep milestones issue-only, Release and the scheduled data collections | Never cancelled: a newer run waits, and GitHub keeps only the newest waiting run. | A run cancelled while writing can leave its change half made. |
| Read-only reports: label and settings drift, Link check, OpenSSF Scorecard | A newer run cancels the one it supersedes. | The newer run reports the same or a newer state. |

CodeQL keeps its own rule until
[#658](https://github.com/danielep71/K-TEMPLATE/issues/658) settles its
triggers. `CONCURRENCY_FAMILIES` in `tests/test_workflow_controls.py` places
every workflow; the test fails when a workflow has no family or breaks its
family's rule.

## 🔒 Private repositories

The report reads the repository's own API and writes local files. It sends
nothing to any other service, and the files can contain workflow and branch
names: keep them out of public places when the repository is private.
