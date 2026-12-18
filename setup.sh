#!/bin/sh
# macOS / Linux launcher for the Auto-Orchestrator setup wizard.
# Finds Python 3.11 or newer (python3.11, then python3) and runs tools/setup_wizard.py
# with all arguments. It downloads nothing and runs no downloaded code.
#   ./setup.sh               guided setup
#   ./setup.sh --dry-run     print the plan only
#   ./setup.sh --yes         accept the defaults
set -eu

here=$(cd "$(dirname "$0")" && pwd)
pick=""
for candidate in python3.11 python3; do
  if command -v "$candidate" >/dev/null 2>&1; then
    if "$candidate" -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)' >/dev/null 2>&1; then
      pick="$candidate"
      break
    fi
  fi
done

if [ -z "$pick" ]; then
  echo "error: Python 3.11 or newer was not found (tried python3.11 and python3)." >&2
  echo "Install it from https://www.python.org/downloads/ (macOS: brew install python@3.11)," >&2
  echo "then run ./setup.sh again." >&2
  exit 1
fi

exec "$pick" "$here/tools/setup_wizard.py" "$@"
