#!/bin/bash
# Bandit gate — same scan the pre-push hook runs (bandit -c pyproject.toml -r .
# --severity-level medium), asserted twice:
#
#   1. exit status: 0 means no medium-or-higher findings;
#   2. zero WARNING lines on stderr: [manager] "Test in comment: X is not a
#      test name" fires when a `# nosec` comment carries prose after the test
#      id (keep `# nosec Bxxx` alone and move the rationale to a comment of its
#      own), and [tester] "nosec encountered ... but no failed test" fires when
#      a named-code suppression does not cover every node on its line — drop
#      the marker when nothing needs suppressing, or use a bare `# nosec` when
#      it does.
#
# Bandit writes these diagnostics to stderr while still exiting 0, so the
# hook's exit code alone lets thousands of warnings accumulate unseen.
#
# Two modes (#4630 — the full `-r .` scan costs ~60s and made every push look
# hung):
#   no args        -> full repo scan (make bandit / make ci / manual runs)
#   file args      -> scan only the changed files (pre-push hook). Bandit
#                     findings are per-file, so scoping cannot hide one: a
#                     medium+ issue can only exist in a file this push
#                     touched. Files under bandit's own exclude_dirs are
#                     filtered out here because bandit does NOT apply
#                     exclude_dirs to explicitly-passed files. A pyproject.toml
#                     arg forces the full scan — it can change the gate itself.
set -euo pipefail
REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
cd "$REPO_ROOT"
PYTHON="$("$(dirname "${BASH_SOURCE[0]}")/repo-python.sh")" || exit 1

if ! "$PYTHON" -c 'import bandit' >/dev/null 2>&1; then
    echo "bandit is not installed for '$PYTHON'. It checked nothing; this is not a pass."
    exit 1
fi

warnings="$(mktemp)"
findings="$(mktemp)"
trap 'rm -f "$warnings" "$findings"' EXIT

if [ "$#" -eq 0 ]; then
    scan_args=(-r .)
else
    selection="$("$PYTHON" - "$@" <<'PY'
import fnmatch
import os
import sys
import tomllib

root = os.getcwd()
with open("pyproject.toml", "rb") as fh:
    cfg = tomllib.load(fh)
excl = cfg.get("tool", {}).get("bandit", {}).get("exclude_dirs") or []

args = sys.argv[1:]
if any(os.path.basename(a) == "pyproject.toml" for a in args):
    print("FULL")
    raise SystemExit

files = []
for arg in args:
    if not arg.endswith(".py") or not os.path.isfile(arg):
        continue
    norm = "./" + arg
    if any(x and (fnmatch.fnmatch(norm, x) or x in norm) for x in excl):
        continue
    files.append(arg)
print("\n".join(files))
PY
)"
    if [ "$selection" = "FULL" ]; then
        scan_args=(-r .)
    elif [ -z "$selection" ]; then
        echo "bandit: no scannable Python files in change set — skipping"
        exit 0
    else
        mapfile -t scan_args <<< "$selection"
    fi
fi

# `python -m bandit` loses the formatter entry points on this host's
# Python 3.13.5 + bandit 1.9.4 combo (argparse sees `-f` choices as empty and
# exits 2 before scanning), while the console script next to the interpreter
# works. Prefer it; fall back to -m where no script exists.
BANDIT_BIN="$(dirname "$PYTHON")/bandit"
if [ -x "$BANDIT_BIN" ]; then
    bandit_cmd=("$BANDIT_BIN")
else
    bandit_cmd=("$PYTHON" -m bandit)
fi

set +e
"${bandit_cmd[@]}" -c pyproject.toml "${scan_args[@]}" --severity-level medium -q -f txt \
    >"$findings" 2>"$warnings"
status=$?
set -e

fail=0
if [ "$status" -ne 0 ]; then
    echo "bandit: medium-or-higher findings present (exit $status)"
    grep "Location:" "$findings" | head -20
    fail=1
fi
if grep -q "WARNING" "$warnings"; then
    echo "bandit: $(grep -c WARNING "$warnings") warning(s) — malformed or dead nosec comments"
    grep "WARNING" "$warnings" | sort -u | head -20
    fail=1
fi

if [ "$fail" -eq 0 ]; then
    echo "bandit: no medium+ findings, no warnings"
fi
exit "$fail"
