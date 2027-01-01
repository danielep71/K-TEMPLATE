# 🔐 Moving a repository to private

This playbook turns a public repository created from the template into a
private one, checks the result and turns it back if needed. Read it with
[private repositories](PRIVATE_REPOSITORIES.md), which lists what a private
repository cannot run. I change the visibility and the settings myself, with
administrator access to the repository; every other step only reads. Each
step names who runs it and how its result is checked:

- **Me:** steps that need administrator access, or my decision.
- **Write access:** manual runs of a workflow, which GitHub allows only with
  write access to the repository
  ([manual runs](https://docs.github.com/en/actions/how-tos/manage-workflow-runs/manually-run-a-workflow)).
- **Read access:** steps that need only read access and an authenticated
  GitHub CLI, such as reading a run's summary; anyone helping with the
  migration can run them.

## ⚠️ What cannot be undone

From GitHub's
[visibility documentation](https://docs.github.com/en/repositories/managing-your-repositorys-settings-and-features/managing-repository-settings/setting-repository-visibility),
checked on 2026-12-30:

- **Stars and watchers are erased**, both when the repository becomes private
  and when it becomes public again.
- **Public forks stay public** and are detached into a network of their own.
  Whatever they hold stays public.
- **Going back to public publishes the private period:** its Actions history
  and logs become visible to everyone, and its changes appear as activity.
- **Custom Dependabot alert rules are disabled** without GitHub Code Security.

The rollback below restores the visibility and the public profile of the
workflows, not these.

## ✅ Preconditions

| Precondition | Who | How it is checked |
| --- | --- | --- |
| The repository has the private profile: [private repositories](PRIVATE_REPOSITORIES.md) exists, and its `PrivateProfileTests` pass | Read access | The integrity check of step 1 passes |
| No release is in progress: no draft release, and no tag waiting for its workflow | Me | **Releases** shows no draft; the last **Release** run has finished |
| I accept the losses above and the controls that become `NOT AVAILABLE` | Me | Recorded in the migration record, with the date |
| The account can pay what the repository will cost | Me | Steps 3 and 4 below, against the budget I set |

## 📝 Before the change

Run each step on the default branch, and keep its output in the migration
record.

| Step | Who | What passes |
| --- | --- | --- |
| 1. Repository integrity | Read access | `repository: PASS` |
| 2. Settings baseline | Me | No drift: the check exits 0 |
| 3. Usage before | Read access | The report covers 14 days. Its billed minutes, halved, are the minutes per week before |
| 4. Expected cost | Read access | Scenarios `2-private` and `3-private-lightweight` give the monthly charge after the included amount |
| 5. Public-only references | Read access | Every match is listed, with what happens to it (next paragraph) |
| 6. Capabilities | Me | `CODE_SCANNING` and `RELEASE_ATTESTATIONS` stay unset, unless the product is bought. The expected `NOT AVAILABLE` controls are listed |

1. Repository integrity. `--template false` says the repository is not the
   template, so that the template-only check runs too; without it that check
   is skipped and the result is `INCOMPLETE`, not `PASS`:

   ```sh
   python tools/check_repository.py --template false
   ```

2. Settings baseline, with my administrator token, writing a dated record:

   ```sh
   python tools/setup_repository.py --repo OWNER/NAME --check --report test-results/migration/settings-before.md
   ```

3. Usage of the last 14 days, kept for the comparison after the change:

   ```sh
   GITHUB_TOKEN="$(gh auth token)" python tools/ci_usage.py --repository OWNER/NAME --since YYYY-MM-DD --export test-results/migration/before.json --output-dir test-results/migration/before
   ```

4. Expected cost. The included amount belongs to the account, so give the
   exports of every private repository of the account with this one:

   ```sh
   python tools/ci_portfolio.py test-results/migration/before.json --scenario tools/ci_scenarios/2-private.json tools/ci_scenarios/3-private-lightweight.json --output-dir test-results/migration/cost
   ```

5. Links and badges that work only while the repository is public:

   ```sh
   git grep -nE "raw\.githubusercontent\.com/OWNER/NAME|github\.com/OWNER/NAME/wiki|OWNER\.github\.io/NAME" -- "*.md"
   ```

   - **Badges:** a badge that reads a file of the repository stops
     rendering.
   - **Wiki links:** the weekly link check reports them `NOT AVAILABLE`.
   - **Absolute links:** absolute links into the repository answer 404 to
     readers without access; relative links keep working.

6. Capabilities: list the controls the run summaries will report
   `NOT AVAILABLE`, from the matrix of
   [private repositories](PRIVATE_REPOSITORIES.md#-capability-matrix):
   - normally code scanning, OpenSSF Scorecard and the build provenance
     attestation;
   - wiki links, if the Markdown has any.

   The setup script also skips secret scanning, push protection and private
   vulnerability reporting. While the repository is private, the security
   policy's contact form is its reporting channel.

## 🔀 The change

In **Settings → General → Danger Zone → Change visibility**, I choose
**Private** and confirm. Then, with read access, check:

```sh
gh api repos/OWNER/NAME --jq .visibility
```

It prints `private`. Record the date and time of the change.

## 🔎 After the change

| Check | Who | What passes |
| --- | --- | --- |
| The next pull request | Read access | **Repository integrity** reports and passes; the pull request can merge |
| Code scanning | Write access starts it; read access reads it | A manual run of **CodeQL** from **Actions** ends with `NOT AVAILABLE: code scanning (…)` in its summary, and no analysis job runs |
| Scorecard | Write access starts it; read access reads it | A manual run of **Scorecard** on the default branch ends with `NOT AVAILABLE: OpenSSF Scorecard (…)` in its summary |
| Settings | Me | The settings check lists private vulnerability reporting, secret scanning and push protection as `not applied (public repositories only)`, not as drift, and exits 0 |
| Nothing leaves GitHub | Read access | The run logs name no host outside GitHub beyond those [private repositories](PRIVATE_REPOSITORIES.md#-what-leaves-github) lists |
| Usage after | Read access | 14 days after the change, the comparison below |

```sh
python tools/setup_repository.py --repo OWNER/NAME --check --report test-results/migration/settings-after.md
```

```sh
GITHUB_TOKEN="$(gh auth token)" python tools/ci_usage.py --repository OWNER/NAME --since YYYY-MM-DD --compare test-results/migration/before/report.json --output-dir test-results/migration/after
```

## ↩️ Rollback

When a stop criterion of the migration record is met, or I decide to go
back:

1. **Me:** before publishing anything, I review what the private period
   added: its commits, issues, pull requests and Actions logs all become
   public. I run the
   [distribution review](DISTRIBUTION.md) on that period.
2. **Me:** in **Settings → General → Danger Zone → Change visibility**, I
   choose **Public** and confirm.
3. **Read access:** `gh api repos/OWNER/NAME --jq .visibility` prints
   `public`.
4. **Me:** I run the settings script in preview, then apply the plan it
   prints, so that private vulnerability reporting, secret scanning and push
   protection are enabled again
   ([repository setup](../setup/REPOSITORY_SETUP.md)). Its `--check` then
   passes.
5. **Write access**, then **read access:** a manual run of **CodeQL** and of
   **Scorecard** analyzes again, and no summary reports `NOT AVAILABLE`.
   **Repository integrity** passes on the default branch.

The public profile needs no code change: every gate reads the visibility
when it runs.

## 📊 Migration record

Keep the record of a migration in an issue of the repository:

- the dates;
- my acceptance;
- the output of each step above;
- the measurements;
- the decision.

For a first migration, a pilot, it also states:

- **Measurements:**
  - minutes per week before and after, by workflow, from the two usage
    reports;
  - the controls reported `NOT AVAILABLE`, expected against observed in the
    run summaries;
  - the monthly charge projected against the included amount and the budget.
- **Stop criteria**, any one of which starts the rollback:
  - **Repository integrity** fails or stops reporting because of the change;
  - a control that did not run has no `NOT AVAILABLE` line, or a summary
    reads as a pass for it;
  - a run sends anything outside GitHub beyond the listed hosts;
  - the projected monthly charge of the account exceeds my budget;
  - a public-only feature turns out to be needed.
