# 🔒 Private repositories

A repository created from this template can be private. Some security
controls then need a paid GitHub product, or do not apply, and cannot run.
This guide records which ones, what each workflow does instead, and what
leaves GitHub. The rule throughout: **a control that did not run is reported
`NOT AVAILABLE`, with its reason, and is never worded as a pass.**

## 📋 Capability matrix

Checked on **2026-12-30** against GitHub's documentation, for a private
repository of a personal account on GitHub Pro. An organization plan, or a
product bought for it, changes the right-hand column; read the sources again
before relying on it.

| Capability | Public repository | Private repository, personal GitHub Pro | This template's workflows |
| --- | --- | --- | --- |
| Standard GitHub-hosted runners | Free | Billed after the included usage ($18 a month on Pro) | Every job; costs in [Actions usage](CI_USAGE.md) |
| Protected branches and rulesets | Yes | Yes | **Repository integrity** stays the required check |
| CodeQL code scanning | Yes | Needs GitHub Code Security, sold for Team and Enterprise Cloud | `NOT AVAILABLE` unless `CODE_SCANNING` is `enabled` |
| Secret scanning and push protection | Yes | Needs GitHub Secret Protection, sold for Team and Enterprise Cloud | Skipped with a note by the [setup script](SETTINGS.md#security) |
| Dependency review | Yes | Needs GitHub Code Security | Not used |
| Dependabot alerts and security updates | Yes | Yes, on every plan | Enabled by the setup script |
| Artifact attestations | Yes, signed by Sigstore's public instance | Only on GitHub Enterprise Cloud | `NOT AVAILABLE` unless `RELEASE_ATTESTATIONS` is `enabled` |
| OpenSSF Scorecard | Yes | Does not apply: it publishes its results | `NOT AVAILABLE` |
| Wiki | Yes | Yes | Wiki links are `NOT AVAILABLE` to the weekly link check, which requests anonymously |
| GitHub Pages | Yes | Published pages are public; access control needs an organization on Enterprise Cloud | Not used |

Sources:

- [GitHub's plans](https://docs.github.com/en/get-started/learning-about-github/githubs-plans):
  Pro's included Actions usage, protected branches, wikis and Pages in private
  repositories, and the Enterprise Cloud requirement for private Pages.
- [GitHub security features](https://docs.github.com/en/code-security/getting-started/github-security-features):
  the features on every plan (Dependabot, rulesets), the ones in GitHub Code
  Security and GitHub Secret Protection, which Team and Enterprise Cloud can
  buy, and the Enterprise Cloud requirement for attestations in private
  repositories.
- [GitHub Actions billing](https://docs.github.com/en/billing/concepts/product-billing/github-actions):
  standard runners are free in public repositories.
- [Artifact attestations](https://docs.github.com/en/actions/concepts/security/artifact-attestations):
  a public repository's attestations use Sigstore's public instance and its
  public transparency log; a private repository's use GitHub's own instance,
  which has no transparency log.

The matrix is documentation, not code: no workflow reads it. Each workflow
reads the repository's own state, as the next section describes.

## 🚦 What each workflow does

The profile of a repository is its own state, read when a workflow runs: its
visibility, from the API or the event, and two repository variables that turn
on a paid capability. There is no separate profile file, which could fall out
of step with that state, and the workflow token cannot read the security
settings that a file would have to be checked against. The runner profile of
[#670](https://github.com/danielep71/K-TEMPLATE/issues/670) follows the same
rule, with its own variable.

| Control | Where it is decided | Runs when | Otherwise |
| --- | --- | --- | --- |
| Code scanning | `codeql.yml`, job *Code scanning availability* | The repository is public, or `CODE_SCANNING` is `enabled` | `NOT AVAILABLE: code scanning (the repository is private and CODE_SCANNING is not "enabled"); no analysis ran.` |
| OpenSSF Scorecard | `scorecard.yml`, job *Repository visibility* | The repository is public | `NOT AVAILABLE: OpenSSF Scorecard (the repository is private, and Scorecard publishes its results); no analysis ran.` |
| Build provenance attestation | `release.yml`, job *Attest build provenance* | The repository is public, or `RELEASE_ATTESTATIONS` is `enabled` | The draft's notes say the bundle is not attested, and its job writes `NOT AVAILABLE: build provenance attestation (this private repository does not enable RELEASE_ATTESTATIONS); the bundle is not attested.` |
| Wiki links | `link-check.yml`, `tools/check_links.py --external` | The repository answers anonymous requests | Each wiki link is printed `NOT AVAILABLE` and named in the job summary |

Each line goes to the job summary and as a notice to the run. The job that
writes it succeeds and the gated jobs are skipped, so the run is not red; the
summary is what tells a reader that nothing was analyzed. When the CodeQL or
Scorecard workflow cannot read the visibility, its deciding job fails rather
than skip anything.

Set `CODE_SCANNING` or `RELEASE_ATTESTATIONS` to `enabled` only where the
product is bought: without it the analysis or the attestation fails, and no
release draft is created
([release workflow](../../RELEASING.md#7-publish-and-verify)).

Dependabot's version updates run on every repository and do not change with
the visibility.

## 🧾 Release evidence

`tools/release.py verify-published` reports, for the release commit:

- the attestation: `NOT AVAILABLE` only on a private repository whose
  release notes say the bundle is not attested. A repository that GitHub
  does not report as private must attest, and notes that say otherwise fail;
- code scanning and OpenSSF Scorecard, from the commit's check runs: `PASS`
  when they succeeded, `NOT AVAILABLE` on a private repository where they did
  not run, and a `NOTE` with what it found otherwise.

The last line keeps the verdict of the checks that ran and names every
control `NOT AVAILABLE`, so the evidence record lists them apart from the
ones that passed ([evidence record](../../RELEASING.md#evidence-record)).

## 🌐 What leaves GitHub

Nothing sends repository content, reports or metadata to a service outside
GitHub, except from a public repository:

| Step | Reaches | Sends |
| --- | --- | --- |
| Scorecard analysis | The OpenSSF Scorecard service | Its results; public repositories only |
| Build provenance attestation | Sigstore's public transparency log | The attestation of a public repository; a private repository's stays with GitHub |
| External links of the link check | Each external link in the Markdown files | Only the request; the repository's own URLs are never requested |
| Python and Node.js set-up, the pinned installs | PyPI, the Node.js and Python downloads | Nothing: downloads only, checked against their hashes |

Artifacts and SARIF results stay in the same repository on GitHub.

`PrivateProfileTests` in `tests/test_workflow_controls.py` holds these rules:

- **Every action:** it is classified by where it sends data, and one that
  publishes outside GitHub runs only on a public repository.
- **Every run step:** any non-GitHub host, network command or upload option
  in it fails the test unless the step is listed with what it sends.
- **The private profile:** the deciding steps run with the visibility stubbed
  as `private`, and each must write its `NOT AVAILABLE` line.
