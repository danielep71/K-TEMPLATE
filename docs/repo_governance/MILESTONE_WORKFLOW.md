# 🧷 Milestone workflow

Milestones belong to issues only: they group the work of a release, and a
pull request that carries one is counted twice in its progress. The
**Keep milestones issue-only** workflow
([`pr-milestones.yml`](../../.github/workflows/pr-milestones.yml)) removes any
milestone a pull request gets. This guide is the standard for that workflow in
this repository and in every repository that holds a copy of it: what it does,
why it is built this way, how it is watched, and when a different
implementation is justified. The label rules are in
[ISSUE_LABELS.md](ISSUE_LABELS.md).

## 📐 The standard

| Part | Rule |
| --- | --- |
| Pull request event | `pull_request`, types `opened`, `reopened`, `edited` and `milestoned`. Never `pull_request_target`. |
| Same repository | The run removes the milestone of that pull request at once. |
| Fork | The job condition skips the run. The daily scan removes the milestone. |
| Dependabot | The run starts, and GitHub gives it a read-only token. Its refusal is the one error the job accepts; the daily scan removes the milestone. |
| Scan | Every pull request, open, closed and merged, on a schedule once a day at 03:17 UTC, on a manual run, and on a push that changes the workflow file to the default branch. |
| Permissions | `permissions: {}` for the workflow; `issues: read` and `pull-requests: write` for the job that changes pull requests; `actions: read` for the job that watches the schedule. |
| Code | One inline Python script per job, standard library only. No checkout, no other action, no secret but the run's own `github.token`. |
| Checks | The script reads the live object before changing it, refuses an issue, reads the pull request again after the change and fails if the milestone is still there. A second run changes nothing. |
| Concurrency | One group per pull request, and one for the scans, with `cancel-in-progress: false`: a group keeps one pending run, so a shared group would drop the events of other pull requests. |
| Report | The job summary names the scope and lists each pull request and the milestone removed, or says that nothing was removed. |

## 🔒 Why `pull_request`

- `pull_request_target` runs the workflow from the base branch with a write
  token and access to secrets, for code that a stranger controls. That is why
  GitHub blocks it by default in a public repository: a run ends in
  `startup_failure`, with no job and no message. Lifting the block is a
  setting of the repository, and the workflow does not need it.
- The job needs no secret and never reads the contents of a pull request. It
  changes one field of the pull request through the API, so the write token
  of `pull_request` is enough wherever GitHub gives the run one.
- GitHub gives a `pull_request` run a read-only token for a pull request from
  a fork, and for a run that Dependabot started. The standard does not work
  around that with a personal access token or an App secret, which would
  add a credential, and an owner for it, to every repository. A delay of up
  to a day is the price, and the scan pays it.
- The job never checks out or executes pull-request code, so a branch name,
  title or milestone name is data. Milestone titles are escaped in the
  summary, and an error body is reduced to one line before it is printed as an
  annotation.

## 🚦 Which refusals are expected

A run that cannot write answers with HTTP 403 and the message `Resource not
accessible by integration`. The job accepts that answer only when both hold:

1. the event is `pull_request`, and the pull request comes from another
   repository or the sender is `dependabot[bot]`; and
2. the status is 403 and the body says the integration cannot access the
   resource.

Then it records a notice and a summary that defers the removal to the scan,
and passes. Anything else fails the job after it prints the status, the URL
and the body as an error annotation, whose title tells the kinds apart:

- *rate limit*: status 429, a body that says so, or no request left in the
  response headers;
- *authorization failure*: any other 401 or 403, for example a pull request
  of this repository whose token cannot write, because the workflow
  permissions or the repository's Actions policy changed;
- *request failure*: anything else, such as a 5xx answer.

A scan has no expected refusal: its token can write, so it fails on every
error.

## 👁️ Watching the schedule

The scan is the only repair for a pull request that its event could not
change, and a stopped schedule leaves no run to fail. GitHub disables
scheduled workflows of a public repository after 60 days without repository
activity, and a run can start late or be dropped under load. The **Check the
scheduled scan** job of the same workflow looks at the schedule on each pull
request event of this repository and on each manual run, with a token that can
only read Actions. It fails, with the cause and a link to the run, when:

- the workflow is disabled, which it reports with GitHub's state;
- no scheduled run exists and the workflow is more than 72 hours old; a
  workflow younger than that has had no chance to run yet and passes;
- the newest scheduled run started more than 72 hours ago: GitHub can start a
  daily run many hours late, so two runs can be 40 hours apart, and the limit
  tolerates that and one dropped run; the third missing day shows; or
- the newest finished scheduled run did not succeed.

The job reports a stale or failed schedule on each pull request until the
next scheduled run succeeds or someone enables the workflow again. It does not
block a merge unless the repository's rules require it. A workflow that GitHub
has disabled may start no job at all, and then this job cannot report it:
GitHub's notification of the disabled workflow and the Actions tab are the
signals.

## 🧪 Tests

`tests/test_workflow_controls.py` fails when:

- the triggers, the schedule or the permissions of either job differ from the
  standard, a job checks out code or uses a secret, or any workflow is
  started by `pull_request_target`;
- a fork pull request is not skipped by the job condition;
- the refusal of a read-only token is accepted for a pull request of this
  repository, or for any status, body or event other than the expected ones;
  a rate limit passes as an authorization failure; or a failure is published
  as a deferral;
- the scan skips a page, a closed or a merged pull request, repeats a change,
  touches an issue, or accepts a milestone that is still set after the change;
- the watch job passes a disabled workflow, a missing, stale or unsuccessful
  scheduled run, or fails a run in progress or a young workflow.

Run them with `python -m unittest tests.test_workflow_controls` after
`python -m pip install -r .github/requirements.txt`.

## 🔁 When an alternative is justified

Keep this implementation. A different one is justified only for a reason that
this standard cannot meet, such as a platform whose runner or API differs, or
a repository whose rules forbid a scheduled workflow. Then:

- keep every row of [the standard](#-the-standard) that the reason does not
  touch, including the checks, the tests and the watch;
- never use `pull_request_target`, check out or run pull-request code, add a
  secret, or turn a failure into a warning;
- write the reason and the difference in the repository's own governance
  guide, next to a test that fails if the difference disappears, so that the
  next copy of this file does not undo it.

A different schedule time, to avoid a collision, changes the cron line and the
`17 3 * * *` of the test only.

## ✅ Operational completion

The workflow works only when it is on the default branch: a schedule starts
from that branch's copy, and a `pull_request_target` trigger left on it keeps
producing `startup_failure` runs. After a change reaches the default branch:

1. A pull request opened afterwards, given a milestone, shows the milestone
   removed in the run of that pull request.
2. A scheduled run completes successfully, and the next pull request event
   passes **Check the scheduled scan**.
3. No pull request shows a `pull_request_target` run in `startup_failure`.
4. **Repository integrity** passes.
