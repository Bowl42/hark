# Secret scan

Run scripts/setup.sh to request hook registration. Install Python 3
and Gitleaks 8.30.1. The hook checks the index and local Git email. CI warns
about unapproved email addresses and rejects unapproved content.

Rebase your topic branch to update it. Do not merge main into the branch.
The scan includes first-parent merge diffs to catch edits made during conflict
resolution. Merging main can therefore report older changes from main again.

CI checks the full topic branch against the default branch on each push.
Pull requests use the current base, including after a base change. A default
branch push normally starts at the previous tip. If that object is missing,
the workflow falls back to the pre-policy commit recorded in the workflow.

The scan fails closed on submodule changes (mode 160000) and files larger
than 32 MiB because it cannot inspect their contents within the scan limit.

The staged hook optionally reads
`~/.config/secret-scan/internal-domain.sha256`. Use one 64-character
lowercase hexadecimal SHA-256 digest per line. Blank lines and lines starting
with `#` are ignored. Missing, empty or unreadable files disable this check.
Malformed entries stop the commit. CI never reads the file.

## Local publication checks

Both effective Git identities must use the approved Gmail address at commit time.
Non-UTC dates produce at most one reminder per invocation on standard error.
They do not block a commit or push. Set TZ=UTC for future commits if desired.
The commit message hook checks the proposed message. Push checks each personal role against the local identity table.
Other contributors and bots need no registration. Content checks apply to
everyone, including intermediate commits. Existing refs use old..tip for
identity. New refs exclude only the destination tracking history. Content
covers the union of that range and the default branch range.

Optional local files next to internal-domain.sha256 are denied-email.sha256
(one lowercase SHA-256 per lowercased address) and two case-insensitive lists.
deny-words matches literal substrings and deny-words-whole matches literal
words bounded by non-word characters or line ends. Use one entry per line
and keep both files private with mode 0600. Missing lists are optional.
Local publication checks reject unreadable files.

The two word lists apply only to new changes. Pre-commit checks staged
added lines. Pre-push and scripts/publish.sh check added lines in each
outgoing commit, along with its message and author and committer names.
Existing lines on main, deleted lines and unchanged context do not trigger
these lists. Full-tree scans do not use either list. Identity and domain
checks run independently.

Fetch origin and run git remote set-head origin -a before publishing. Content checks also use the local
origin/HEAD default branch baseline, including empty and rewritten branches. A missing baseline or an out-of-date local copy
blocks publication. Deleting a branch introduces no new commits.
Revision scans read policy files from the tip. Annotated tags are inspected
at every level. Known personal taggers follow the same identity rules as authors
and committers. Co-Authored-By and Signed-off-by accept external addresses,
including bots. Only exact lowercased address hashes in denied-email.sha256
block trailer addresses. Message text still goes through the content checks.
The live origin default branch must exist and match its local tracking ref.

Use an existing local bare directory with mode 0700 for staging. It must
differ from origin. From a clean checkout, run scripts/publish.sh after
staging the same branch and commit. The script prints a command for review
after verification and never pushes.
