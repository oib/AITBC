#!/usr/bin/env bash
# pytest gate wrapper (#4236).
#
# A single stale import used to end `make test` / `make test-required` with
# a bare "Interrupted: errors during collection" — pytest's exit code was
# right but the offending file was buried in scrollback. This wrapper runs
# pytest, keeps its exit code, and on failure re-prints every collection
# or error-summary file as a loud ::error:: line so CI and terminals name
# the file immediately.
#
# Usage: pytest-gate.sh <pytest args...>   (PYTHON -m pytest ...)
set -euo pipefail

out="$(mktemp "${TMPDIR:-/tmp}/pytest-gate.XXXXXX")"
trap 'rm -f "$out"' EXIT

rc=0
"$@" 2>&1 | tee "$out" || rc=$?
[ "$rc" -eq 0 ] && exit 0

# Collection-error headers look like:  ____ ERROR collecting tests/x.py ____
# Error-summary lines look like:     ERROR tests/x.py
files=$(
    {
        grep -oE 'ERROR collecting [^ ]+' "$out" | awk '{print $3}'
        grep -E '^ERROR [^ ]+' "$out" | awk '{print $2}'
    } | sort -u | grep -v '^$' || true
)
if [ -n "$files" ]; then
    echo "-------------------------------------------------------------------"
    echo "PYTEST ERRORS — offending files:"
    printf '%s\n' "$files" | sed 's/^/  ::error:: /'
    echo "-------------------------------------------------------------------"
fi
exit "$rc"
