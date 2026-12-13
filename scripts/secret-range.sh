#!/bin/sh
# The argument is the last main commit before this policy was introduced.
set -eu
cd "$(dirname "$0")/.."
case "$GITHUB_REF" in refs/tags/*) exit 0 ;; esac
default="refs/remotes/origin/$DEFAULT_BRANCH"
if [ "$GITHUB_EVENT_NAME" = push ] && [ "$GITHUB_REF" != "refs/heads/$DEFAULT_BRANCH" ]; then
  base=$default
elif git cat-file -e "$BASE^{commit}" 2>/dev/null; then
  base=$BASE
elif [ "$GITHUB_REF" = "refs/heads/$DEFAULT_BRANCH" ]; then
  base=$1
else
  base=$default
fi
range="$base..$TIP"
first=$(git rev-list -1 "$range")
if [ -n "$first" ]; then
  printf '%s\n' "$range"
fi
