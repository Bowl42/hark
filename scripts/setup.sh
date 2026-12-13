#!/bin/sh
set -eu
cd "$(dirname "$0")/.."
global_hooks=$(git config --global --path --get core.hooksPath || :)
if [ "$global_hooks" != "$HOME/.config/git/hooks" ]; then
  git config --local core.hooksPath .githooks
fi
echo "Hooks enabled. Install Python 3 and Gitleaks 8.30.1 before committing."
