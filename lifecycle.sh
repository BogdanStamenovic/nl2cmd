#!/bin/sh
# ownbox lifecycle entry: builds the venv (uv if present, else python3 -m venv), then hands off
# to `nl2cmd setup|update|remove`. Run from the checkout directory.
set -eu
step=$1; shift
cd "$(dirname "$0")"
if [ "$step" != remove ] || [ ! -x .venv/bin/python ]; then
  if command -v uv >/dev/null 2>&1; then
    [ -x .venv/bin/python ] || uv venv -q --python '>=3.11' .venv
    uv pip install -q --python .venv/bin/python -e .
  else
    [ -x .venv/bin/python ] || python3 -m venv .venv
    .venv/bin/python -m pip install -q -e .
  fi
fi
exec .venv/bin/python -m nl2cmd "$step" "$@"
