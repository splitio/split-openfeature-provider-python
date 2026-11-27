#!/usr/bin/env sh
# One-command runner: creates a local venv on first run, installs deps, runs the demo.
set -e
cd "$(dirname "$0")"
[ -d .venv ] || python3 -m venv .venv
. .venv/bin/activate
pip install -q -r requirements.txt
exec python main.py "$@"
