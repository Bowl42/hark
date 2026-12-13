#!/bin/sh
set -eu
cd "$(dirname "$0")/.."
git config --local core.hooksPath .githooks
echo "Hooks enabled. Install Python 3 and Gitleaks 8.30.1 before committing."
