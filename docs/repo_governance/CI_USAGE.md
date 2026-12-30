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

The comparison lists the total first, then each workflow: the billed
minutes, list cost, runs and cancelled minutes before and after. It
normalises them for activity, so that windows of different length and work
can be compared:

- **Per day:** for every workflow, scheduled and issue workflows included.
- **Per pull request:** for the workflows that pull requests start. The report
  counts a window's pull requests as the distinct head branches of its
  `pull_request` and `pull_request_target` runs, and the comparison names
  both windows with their days and pull requests.

The cost and cancelled minutes also show their relative change. A report
made before pull requests were counted has no figure per pull request: make
it again from its export with `--input`. Activity still differs in kind
between windows, so say how they differ.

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

<a id="portfolio-and-scenarios"></a>

## 💰 Portfolio and scenarios

`tools/ci_portfolio.py` adds up several repositories and asks what they would
cost under another runner configuration. It reads the exports that
`tools/ci_usage.py --export` writes, or reads repositories live with the same
read-only token:

```sh
GITHUB_TOKEN="$(gh auth token)" python tools/ci_portfolio.py OWNER/FIRST OWNER/SECOND --since 2026-12-01 --export-dir test-results/ci-portfolio/exports
```

```sh
python tools/ci_portfolio.py test-results/ci-portfolio/exports/*.json --local-costs local-costs.json
```

A repository that cannot be read is listed under **Not readable** with the
error, and the report covers the others. The report goes to
`test-results/ci-portfolio/`, or to the folder `--output-dir` names, as
`portfolio.json` and `portfolio.md`; the command also prints the Markdown.

How the figures are built:

- **Per job**: each job a runner picked up keeps its workflow file, name,
  branch, event, runner class and running time. A scenario places it again,
  bills it again rounded up to the whole minute, and prices it with
  `tools/ci_prices.json`.
- **30 days**: every figure is scaled to 30 days from the window of its own
  repository, so that windows of different lengths add up.
- **Included amount**: `included` in `tools/ci_prices.json` states the
  monthly compute the account's plan includes, its source and the date it was
  read. It belongs to the account, so it is applied once, to the portfolio
  total, never per repository; the report gives the GitHub charges before and
  after it. Self-hosted minutes do not use it.
- **Visibility**: standard GitHub-hosted runners are free in public
  repositories. A scenario either keeps each repository's visibility or treats
  every repository as private. The list cost, the cost if every repository
  were private, is always shown too.
- **Not included**: artifact storage and the Actions cache, which the plan
  bills separately.
- **Provisional**: a window that ends today can hold runs that have not
  finished. Their unfinished jobs have no known time and are left out of
  every figure; the report names each repository affected, with the number
  of unfinished runs and jobs, and is marked **Provisional**. Read the window
  again once they have ended.

### Scenario files

`tools/ci_scenarios/` holds one JSON file per scenario, and the tool runs all
of them unless `--scenario` names others:

| File | Scenario |
| --- | --- |
| `1-current.json` | Today's workflows and runners, each repository with its visibility |
| `2-private.json` | Every repository private, with today's workflows |
| `3-private-lightweight.json` | Private, with the short governance jobs on `ubuntu-slim` |
| `4-private-hybrid.json` | Private, lightweight runners, and Repository integrity and Minimum Python on a self-hosted Linux runner, except on Dependabot branches |
| `5-hybrid-change-aware.json` | The hybrid scenario, with pull-request runs of Repository integrity shortened by change-aware validation |

A scenario names itself, says whether it keeps each repository's
visibility (`"visibility": "actual"`) or makes every repository private
(`"private"`), and lists its assumptions as sentences: the report prints
them above every figure of the scenario. Its moves are tried in order, and
the first one that matches a job places it:

| Key | Meaning |
| --- | --- |
| `workflow` | The workflow file name, or a pattern such as `*` (required) |
| `job` | A regular expression the job's displayed name must match in full, regardless of case; default any |
| `branch` | A pattern the run's branch must match, such as `dependabot/*`; default any |
| `event` | A list of events the run must come from, such as `["pull_request"]`; default any |
| `to` | The class the job runs in: `A`, `B`, `C` or `D` (required) |
| `duration_factor` | A factor applied to the job's time before it is rounded; default 1 |
| `run_share` | The share of its runs that still happen, above 0 and at most 1; default 1 |
| `sku` | For a move to `D`, the GitHub-hosted price class to use instead of `linux` |

A job no move matches keeps its runner. A move of Excel work, class C, to a
GitHub-hosted class is refused, because no GitHub-hosted runner has Excel.
Durations and shares are inputs, not measurements: state where each comes
from in the assumptions, and replace an estimate once it has been measured.

### Local costs

`--local-costs FILE` adds the monthly cost of running the self-hosted
runners, such as electricity, hardware depreciation and maintenance time:

```json
{"currency": "EUR", "per_month": {"electricity": 4.5, "maintenance": 20}, "assumptions": ["Two hours of maintenance a month at 10 EUR an hour."]}
```

The report shows them in their own section. They are not GitHub charges, and
they are never added to any GitHub figure.

## 🚫 What it cannot see

- The account's bill and discounts: they are on the billing page of the
  account, not in the repository's API. The portfolio report applies the
  included amount stated in `tools/ci_prices.json`, not the account's
  actual balance.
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
| Pull-request checks with evidence: Repository integrity, Minimum Python, CodeQL | As above for a pull request; each push, scheduled or manual run has a group of its own and is never cancelled nor queued. | The push run is the record of its commit: the release verification reads that of Repository integrity, and CodeQL analyzes every commit of the default branch. |
| Writers: Issue triage, Sync issue labels, Keep milestones issue-only, Release and the scheduled data collections | Never cancelled: a newer run waits, and GitHub keeps only the newest waiting run. | A run cancelled while writing can leave its change half made. |
| Read-only reports: label and settings drift, Link check, OpenSSF Scorecard | A newer run cancels the one it supersedes. | The newer run reports the same or a newer state. |

`CONCURRENCY_FAMILIES` in `tests/test_workflow_controls.py` places
every workflow; the test fails when a workflow has no family or breaks its
family's rule.

## 📦 Caches and artifact retention

No workflow uses a dependency cache. The installation steps of Repository
integrity, measured on 20 successful runs in December 2026, take a median of:

| Step | Median | Of which a cache could save |
| --- | ---: | --- |
| Install pinned configuration parser (pip) | 3.5 s | 0.1 s: the download of one wheel |
| Install hash-locked Python quality tools (pip) | 3.0 s | 0.6 s: the downloads; installing takes 1.4 s, which no cache shortens |
| Set up Node.js | 4.0 s | Nothing: the exact pinned version is downloaded from the toolcache's releases, and the label scripts have no dependencies to cache |
| Install checksum-verified actionlint | under 1 s | Nothing measurable |

A cache restore and save costs about as much as it would save, and the job,
a median of 49 seconds, is billed one minute either way. A cache is adopted
only when it saves measurable time; it must then be keyed on the exact hash
of the lock file, and every pip install keeps `--require-hashes`, so a cache
can never change what is installed.

Every artifact is kept 30 days. Together they held 6.5 MB when the
[#652](https://github.com/danielep71/K-TEMPLATE/issues/652) baseline was
read, so storage is not a cost here; none is shortened, because each is the
only copy of its run's detail. Where the evidence outlives the artifact:

| Artifact | Holds | Where the evidence is kept |
| --- | --- | --- |
| `integrity-*` | Each check's log, `report.json` and the job summary | The check run's result stays on its commit. For a release, the evidence record copies the run link and the decisive lines ([RELEASING.md](../../RELEASING.md#evidence-record)) |
| `codeql-pr-*` | The SARIF of a pull request's analysis | The default branch's results in code scanning. A pull request's analysis can be run again on its merge commit |
| `scorecard-*` | The Scorecard SARIF | Code scanning and the public Scorecard service |
| `release-dist-*` | The source bundle and `SHA256SUMS` of a release run | The assets of the published release, with their attestation |
| `issue-triage-*` | The audit report of the open issues | The run summary; a manual run repeats the audit on the live issues |
| `label-drift-*` | The drift report of the live labels | The run summary; a manual run repeats the comparison |

`ARTIFACT_RETENTION` in `tests/test_workflow_controls.py` lists the same
retention for each artifact, and the test fails when an artifact is added or
its retention changes without this table, or when a setup step turns on a
dependency cache.

## 🔒 Private repositories

The report and the portfolio simulation read the repositories' own API and
write local files. They send nothing to any other service, and the files can
contain repository, workflow, job and branch names: keep them out of public
places when a repository they cover is private.
