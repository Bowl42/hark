#!/bin/sh
set -eu
cd "$(dirname "$0")/.."
registrar="$HOME/.config/git/hooks/register"
if [ -x "$registrar" ]; then
  "$registrar" .githooks
else
  echo "Hook registration pending. Contact the maintainer." >&2
fi
echo "Install Python 3 and Gitleaks 8.30.1 before committing."
