#!/usr/bin/env bash
# Thin wrapper for manual invocation. The real install logic lives in
# `install_engine.py` so it can be reused by the Windows .bat wrapper and
# the cross-platform hook command in `hooks.json`.
set -u
DIR="$(cd "$(dirname "$0")" && pwd)"

# Pick the interpreter before running it: a failed install must keep its own
# output and exit code instead of being retried with another Python.
for python_cmd in python3 python; do
  if command -v "${python_cmd}" >/dev/null 2>&1; then
    exec "${python_cmd}" "${DIR}/install_engine.py"
  fi
done

echo "[repobrain] Python is required but neither 'python3' nor 'python' was found on PATH." >&2
echo "Install Python 3.10+ from https://www.python.org/downloads/ and re-run." >&2
exit 1
