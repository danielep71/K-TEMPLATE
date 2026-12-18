# 📦 Distribution review

Distribution publishes more than the current files. Before anything leaves
the people who already have access, record the review below in an issue and
close it. Do not distribute while that issue is open.

## 🚪 What counts as distribution

- changing the repository's visibility from private to public, or to
  internal in an organization with more members;
- sharing a clone, an archive, an exported module or a workbook with anyone
  who does not already have access;
- publishing a GitHub Release or attaching a file to one;
- granting a new collaborator or team access to a private repository.

Making a repository public publishes its **whole history**: every branch,
tag and reachable commit, and every issue, pull request, comment, workflow
run log and artifact. A file deleted in a later commit is still published
with the commit that added it.

## ✅ The review

Open an issue for the review, triaged like any other, with the `release` and
`security` labels. For a release, file it under the milestone after the
released one, as [release records](../../RELEASING.md#release-records)
describes. Copy this checklist into it, and record for each item what you
checked and what you found:

```markdown
## Distribution review

- What is distributed, to whom, and from which commit:

- [ ] **License.** `LICENSE` is still the intended license for the original
      content.
- [ ] **Provenance.** Every file is original, or carries a compatible license
      with its attribution in `docs/licenses/THIRD_PARTY_NOTICES.txt`.
      The terms of each regulatory source copy under
      `docs/methodology/sources/` allow its redistribution.
- [ ] **Third-party claims.** No employer, client or vendor has a claim on the
      content or on the methods it implements.
- [ ] **History scan.** A scan of every reachable blob found no sensitive
      material. Commit range, pattern categories and redacted findings:
- [ ] **Workbooks.** Each workbook ever committed was inspected as below.
- [ ] **Issues and pull requests.** Their text, comments, edit history and
      attachments contain no confidential material. Edited texts and
      revisions scanned, and how, or what was not checked:
- [ ] **Actions.** No workflow run log or artifact holds sensitive output.
```

Close the issue only when every item is checked. If the review finds
something, fix it as *Handling a finding* describes and review again.

## 🔍 History scan

Scan every blob reachable from any branch or tag, not only the current tree.
From a fresh clone:

```sh
git fetch origin '+refs/heads/*:refs/remotes/origin/*' '+refs/tags/*:refs/tags/*'
# Every reachable blob, with the path it was committed under.
git rev-list --objects --all
# Every binary file ever committed: inspect each one.
git log --all --numstat --format= | awk '$1 == "-" {print $3}' | sort -u
# Search the text of every commit for a pattern.
git rev-list --all | xargs git grep -n -I -i -E 'PATTERN'
```

Search for at least:

- credentials: tokens, keys, passwords, connection strings and private
  certificates, and any file with a
  [secret or key file name](../../SECURITY.md#%EF%B8%8F-data-and-secrets),
  such as `.env`, `*.pem` or `id_rsa`, in any commit: **Repository
  integrity** fails on such a file in the current tree only;
- people: names, email addresses and user names other than your own;
- organizations: employer, client, counterparty and vendor names, internal
  host names, paths and system identifiers;
- real data: portfolio, trade, account or position identifiers, real
  amounts, and any file that is not synthetic.

The review issue becomes public with the repository, so it must not become
another copy of what the scan looks for. Record in it the scanned commit range,
the categories of patterns, such as "client names" or "internal host names",
and each finding redacted to its commit, path and category. Keep the literal
patterns and any sensitive evidence outside the repository, in a private note
or channel; a suspected vulnerability goes through the private reporting
channel in [SECURITY.md](../../SECURITY.md). The `traffic-history` branch,
when it exists, holds aggregate counts only; it is scanned with the rest.

## 📗 Workbooks

A workbook holds content that its exported source and a text diff do not
show. A workbook opened or saved in a Microsoft 365 environment can also
carry the paths, user names, sensitivity label and SharePoint properties of
that environment. `tools/check_workbook_privacy.py` reports them for any
Office Open XML package, by part and kind, never by value:

```sh
python tools/check_workbook_privacy.py FILE
```

**Repository integrity** fails a committed Office Open XML package, other
than a regulatory source copy, that carries macros or any of its findings,
and `tools/release.py verify-published` fails an attached workbook with one.
Both check only the current files. Open each workbook ever committed in Excel
and run **File → Info → Check for Issues → Inspect Document**, or unzip a
`.xlsx`, `.xlsm` or `.xltx` and read its parts. Look for the content below;
*Checked* marks what Repository integrity and `verify-published` check:

| Content | Where it is stored | Checked |
| --- | --- | :---: |
| Author, last editor, company and manager | `docProps/core.xml`, `docProps/app.xml` | ✅ |
| Folder of the last save, any absolute path | `x15ac:absPath` in `xl/workbook.xml` | ✅ |
| OneDrive and SharePoint paths and URLs, network shares, `file:` URLs and paths under a user profile | any XML part, relationship targets in `_rels/` parts included, and the VBA project, `xl/vbaProject.bin` | ✅ |
| The user who reserved the file and the users of shared-workbook revisions | `fileSharing` in `xl/workbook.xml`, `xl/revisions/` | ✅ |
| Microsoft Purview sensitivity labels | `MSIP_Label_*` properties in `docProps/custom.xml`, `docMetadata/LabelInfo.xml` | ✅ |
| SharePoint library properties and schemas, such as `ContentTypeId` or `_dlc_DocId` | `docProps/custom.xml`, `customXml/` | ✅ |
| Hidden and very hidden sheets | `state` attributes in `xl/workbook.xml` | |
| Defined names, including hidden ones | `definedNames` in `xl/workbook.xml` | |
| Links to other workbooks and data connections | `xl/externalLinks/`, `xl/connections.xml` | paths only |
| Comments and threaded comments, with their authors | `xl/comments*.xml`, `xl/threadedComments/`, `xl/persons/` | authors and people only |
| Cached source data of pivot tables | `xl/pivotCache/` | |
| Values left in cells, rows or columns outside the visible range | the sheet parts under `xl/worksheets/` | paths only |

The VBA project inside a workbook can differ from the exported source in the
repository. Export the modules from the workbook itself and read them too.

## 🗨️ Issues and pull requests

The text of an issue, pull request, comment or review can be edited after it
was posted, and GitHub keeps every earlier revision, which any reader can
open from the *edited* label. A secret removed from a comment by editing it
is still published with the revision. The REST API does not return those
revisions; GraphQL does, as `userContentEdits`. With the `gh` CLI signed in
to an account that can read the repository, the commands below list the
edited items and then print their revisions. Replace `OWNER` and `REPO`.

List every edited issue, pull request, comment, review and review comment,
one per line as *kind*, *number* and *node id*:

```sh
ISSUES='query($owner: String!, $name: String!, $endCursor: String) {
  repository(owner: $owner, name: $name) {
    issues(first: 20, after: $endCursor) {
      pageInfo { hasNextPage endCursor }
      nodes {
        number id lastEditedAt
        comments(first: 50) { totalCount nodes { id lastEditedAt } }
      }
    }
  }
}'
PULLS='query($owner: String!, $name: String!, $endCursor: String) {
  repository(owner: $owner, name: $name) {
    pullRequests(first: 10, after: $endCursor) {
      pageInfo { hasNextPage endCursor }
      nodes {
        number id lastEditedAt
        comments(first: 50) { totalCount nodes { id lastEditedAt } }
        reviews(first: 20) {
          totalCount
          nodes {
            id lastEditedAt
            comments(first: 50) { totalCount nodes { id lastEditedAt } }
          }
        }
      }
    }
  }
}'
gh api graphql --paginate -f owner=OWNER -f name=REPO -f query="$ISSUES" --jq '
  .data.repository.issues.nodes[] | . as $i
  | (select(.lastEditedAt) | "issue\t#\(.number)\t\(.id)"),
    (.comments.nodes[] | select(.lastEditedAt) | "comment\t#\($i.number)\t\(.id)"),
    (select(.comments.totalCount > 50) | "TRUNCATED\t#\(.number)")' > edited.tsv
gh api graphql --paginate -f owner=OWNER -f name=REPO -f query="$PULLS" --jq '
  .data.repository.pullRequests.nodes[] | . as $p
  | (select(.lastEditedAt) | "pull request\t#\(.number)\t\(.id)"),
    (.comments.nodes[] | select(.lastEditedAt) | "comment\t#\($p.number)\t\(.id)"),
    (.reviews.nodes[]
      | (select(.lastEditedAt) | "review\t#\($p.number)\t\(.id)"),
        (.comments.nodes[] | select(.lastEditedAt) | "review comment\t#\($p.number)\t\(.id)"),
        (select(.comments.totalCount > 50) | "TRUNCATED\t#\($p.number) review")),
    (select(.comments.totalCount > 50 or .reviews.totalCount > 20) | "TRUNCATED\t#\(.number)")' >> edited.tsv
```

A `TRUNCATED` line names an issue or pull request with more comments or
reviews than one page holds: open it and read it in the browser, or page the
query further. Print the revisions of every other listed item; an item with
more than 100 revisions prints a `TRUNCATED` line of its own, and the
revisions after the first 100 are read in the browser:

```sh
NODE='query($id: ID!) {
  node(id: $id) {
    ... on Comment {
      userContentEdits(first: 100) { totalCount nodes { editedAt diff } }
    }
  }
}'
awk -F'\t' '$1 != "TRUNCATED" {print $3}' edited.tsv | while read -r ID; do
  gh api graphql -f id="$ID" -f query="$NODE" \
    --jq '.data.node.userContentEdits
      | (select(.totalCount > 100) | "TRUNCATED: only 100 of \(.totalCount) revisions"),
        "revisions: \(.totalCount)",
        (.nodes[] | "--- \(.editedAt)\n\(.diff)")'
done
```

Read every revision and search it for the categories of the
[history scan](#-history-scan). Run the commands in a folder outside the
clone, so that `edited.tsv` and the output stay outside the repository: they
hold the text you are looking for. In the checklist, record
the date, how many items were edited by kind, how many revisions you read,
the items that were truncated, and each finding redacted to its issue or pull
request number and category, as the history scan does.

Without GraphQL, for example in a session whose tools reach only the REST API:

- open each issue and pull request in the browser and look for an *edited*
  label beside the author's name in its description, comments and reviews;
  select it to read the earlier revisions, and record how many you opened;
- if that is not possible, leave the item unchecked and record that the edit
  history was not read, and why. A tick without a recorded method is not a
  review; an unchecked item keeps the issue open.

## 🧹 Handling a finding

- **A credential:** revoke or rotate it first. Removing it from the history
  does not undo its exposure.
- **A file or text in the history:** remove it from every commit before you
  distribute, for example with `git filter-repo`, then force-push every
  affected branch and tag. That needs the protection rulesets to be relaxed
  temporarily; restore them and run the settings check afterwards. Every
  existing clone keeps the old history. On GitHub, pull request references
  and cached views can keep it too; GitHub's guide to
  [removing sensitive data](https://docs.github.com/en/authentication/keeping-your-account-and-data-secure/removing-sensitive-data-from-a-repository)
  explains what needs GitHub Support.
- **Issue or pull request text:** edit it, then delete the earlier revisions
  from the comment's edit history, which readers can open. Removing the link
  to an attachment does not delete the file; ask GitHub Support to remove it.
- **A workflow run log or artifact:** delete the run.

Then run the review again from the start.
