#!/usr/bin/env bash
# Offline behavior suite uses a loopback Runtime fixture, never the user's library.
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
if [ "$#" -ne 0 ]; then
  echo "This suite is isolated; no live-store mode is supported." >&2
  exit 1
fi
if [ -z "${PYTHON:-}" ]; then
  for candidate in python3 python py; do
    if command -v "$candidate" >/dev/null 2>&1 && "$candidate" -V >/dev/null 2>&1; then
      PYTHON="$candidate"
      break
    fi
  done
fi
if [ -z "${PYTHON:-}" ]; then
  echo "Python executable not found (tried python3, python, py)." >&2
  exit 1
fi
cd "$ROOT"
exec "$PYTHON" -B -m unittest discover -s tests -p 'test_hooks.py' -v
