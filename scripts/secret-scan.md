# Secret scan

Run scripts/setup.sh from the checkout to enable the hooks. Install Python 3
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
