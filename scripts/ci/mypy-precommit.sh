#!/bin/bash
# MyPy pre-commit hook for clean apps
#
# This hook checked nothing at all until 2026-08-11. It passed `apps/ffmpeg` and
# `apps/whisper` to mypy; the only Python file in either is `main.py`, and
# pyproject.toml excludes `^apps/[^/]+/main\.py$`. mypy treats "directory with no
# checkable files" as a hard error and aborts *before* checking any of the other
# twelve. The abort message contains no "error:" substring, the grep below found
# nothing, and the hook printed "✅ MyPy: All clean apps pass" on every commit.
# Removing those two directories from the list surfaced 29 real errors in 11 files.
#
# Two changes keep it honest:
#   1. Only directories that actually have checkable files are passed.
#   2. mypy's exit code is checked, so a future abort fails the hook instead of
#      being read as success. The grep alone could not tell the difference between
#      "no errors" and "never ran".
#
# The 29 pre-existing errors were recorded in mypy-baseline.txt; the hook fails on
# errors not in that file. Same ratchet as scripts/lint/no_float_money.py: the
# backlog does not block commits, a new error does. Shrink it with --update.
#
# V23-46: the baseline is now empty, so this is a plain gate again. It started at 29
# and five of those were runtime TypeErrors -- calls to PaymentService.create_payment
# and release_payment missing a required argument, on paths that could therefore never
# have completed. Two annotations accounted for most of the rest: pool-hub's services
# declared `db: Session` while every call site passes an AsyncSession (23 `type: ignore`
# comments existed to cover for that one word), and apps/edge's two clients had an
# unannotated `__aenter__`, so `async with Client() as c` bound c as Any and every
# result off it was Any too.
#
# Keep it empty. A baseline that grows back is a baseline nobody reads.
#
# 2026-08-23: cli/ was never in APPS, so 154 source files went unchecked. Its
# errors still leaked into the output whenever an app's import graph happened to
# reach them, which made the gate non-deterministic: hub reported one cli error on
# a warm cache and three on a cold one, <node2> reported none at all. Adding cli to
# APPS makes the coverage explicit and the result reproducible.
#
# The errors that surfaced are recorded here rather than fixed, so the ratchet is
# non-empty again. This is a debt, not a decision to live with: the paragraph above
# still applies. Shrink it with --update as the entries are fixed.
#
# Generate the baseline on a host with the full dependency set. Where torch,
# tenseal or opentelemetry are missing, mypy degrades those imports to Any and the
# 'type: ignore' comments covering them are reported as unused -- roughly 17 bogus
# errors that would otherwise be baselined as real.
#
# 2026-09-05: the hook passed unconditionally again, for the third variant of the
# same root cause. mypy is pinned in requirements-dev.txt, but the CI venv is built
# from requirements.txt (scripts/ci/setup-python-venv.sh defaults to it), which ships
# only mypy-extensions. So `$PYTHON -m mypy` printed "No module named mypy" and exited
# 1 -- and 1 is the code for "ran, found errors", not "did not run". The STATUS > 1
# guard below was written for a mypy that aborts; it cannot see an interpreter that
# has no mypy at all. The error: grep then matched nothing, CURRENT came out empty,
# and the gate reported success while checking zero files. An empty baseline was
# generated the same way and committed.
#
# The tell was in the output the whole time: "56 baselined error(s) no longer
# present" after a run that checked nothing. A whole baseline cannot evaporate at
# once. The preflight below makes the interpreter prove it can import mypy before
# any of this logic runs, because every exit-code check here is downstream of an
# assumption that mypy executed.
#
# aitbc/ was the same defect one layer down, and adding cli did not fix it. The
# top-level package was not in APPS either, so whether it got checked depended on
# whether it happened to be pip-installed on the host: <node2> has aitbc==0.10.18
# with an aitbc.pth, so mypy resolved it in site-packages, called it third-party
# and --ignore-missing-imports silenced it. hub has aitbc-cli and aitbc-shared but
# no bare aitbc, so mypy resolved it from the working tree and checked it as
# first-party. Same commit, same mypy 2.1.0, same ecdsa 0.19.2 -- two errors on one
# host and none on the other. Naming the directory here settles it: an explicit
# path is checked as first-party regardless of what pip has installed.

set -euo pipefail

REPO_DIR="$(cd "$(dirname "$0")/../.." && pwd)"
cd "$REPO_DIR"

BASELINE="scripts/ci/mypy-baseline.txt"

# apps/ffmpeg, apps/whisper, apps/ollama_gate and apps/ai-engine are
# deliberately absent: their only checkable .py sits under an excluded
# main.py, examples/ or tests/ tree (pyproject.toml excludes those), and
# naming them makes mypy abort without checking anything.
#
# #4272: every other apps/ directory is now listed — the gate
# used to cover 14 targets while mypy on the rest found ~230 errors in 9
# directories, so "no new type errors" meant nothing for trading, exchange,
# bridge-monitor and friends. Their pre-existing errors are recorded in
# mypy-baseline.txt (same debt mechanism as cli/ and aitbc/ above); new errors
# still fail. Shrink the baseline with --update as entries are fixed.
APPS=(
  apps/coordinator-api
  apps/blockchain-node
  apps/pool-hub
  apps/edge
  apps/wallet
  apps/agent-coordinator
  apps/market
  apps/api-gateway
  apps/blockchain-event-bridge
  apps/blockchain-explorer
  apps/miner
  apps/zk-circuits
  apps/bridge-monitor
  apps/exchange
  apps/governance
  apps/gpu
  apps/hermes_agent
  apps/ipfs
  apps/memory
  apps/monitoring-service
  apps/ops-signer
  apps/shared-core
  apps/shared-domain
  apps/trading
  cli
  aitbc
)

# Shared resolution: $PYTHON env (validated then trusted — CI sets it), then the
# checkout venv, then the main checkout's venv so a worktree without venv/ still
# finds a runnable interpreter instead of a dependency-poor python3.
PYTHON="$("$(dirname "${BASH_SOURCE[0]}")/repo-python.sh")" || exit 1

# Preflight: prove the interpreter actually has mypy before trusting any exit code
# below. `python -m mypy` with mypy absent exits 1, which is indistinguishable from
# "mypy ran and found errors" -- so this cannot be folded into the STATUS check.
if ! "$PYTHON" -c 'import mypy' >/dev/null 2>&1; then
    echo "MyPy is not installed for '$PYTHON'. It checked nothing; this is not a pass."
    echo "   mypy is pinned in requirements-dev.txt, not requirements.txt."
    echo "   Install it:  $PYTHON -m pip install 'mypy==2.1.0'"
    echo "   Or point PYTHON at an interpreter that has it."
    exit 1
fi

set +e
OUTPUT=$("$PYTHON" -m mypy --show-error-codes --ignore-missing-imports "${APPS[@]}" 2>&1)
STATUS=$?
set -e

# mypy exits 0 (no errors) or 1 (errors found). Anything else -- a bad argument, an
# internal crash, a directory it refuses to walk -- means it did not check the code,
# which is the failure mode this hook was blind to for months.
if [ "$STATUS" -gt 1 ]; then
    echo "❌ MyPy did not run (exit $STATUS). It checked nothing; this is not a pass."
    echo "$OUTPUT" | tail -20
    exit 1
fi

# Strip line numbers so the baseline does not churn when unrelated code moves.
# Sort in the C locale so comm can compare the baseline and current output cleanly.
normalize() { grep -E "(error:|warning:)" | sed 's/:[0-9]*:\( error:\| warning:\)/:\1/' | LC_ALL=C sort -u; }

CURRENT=$(echo "$OUTPUT" | normalize || true)

if [ "${1:-}" = "--update" ]; then
    export LC_ALL=C
    echo "$CURRENT" | sort -u > "$BASELINE"
    echo "✅ MyPy baseline updated: $(grep -c . < "$BASELINE") known error(s)"
    exit 0
fi

touch "$BASELINE"

# `comm` requires both inputs sorted in the same locale. The baseline is committed and may
# not be sorted, and the current output is sorted above.
SORTED_BASELINE=$(mktemp)
export LC_ALL=C
sort -u "$BASELINE" > "$SORTED_BASELINE"

NEW=$(comm -13 "$SORTED_BASELINE" <(echo "$CURRENT") || true)

if [ -n "$NEW" ]; then
    echo "❌ MyPy: new type errors (not in $BASELINE):"
    echo "$NEW" | head -20
    echo ""
    echo "Fix them, or if one is genuinely pre-existing: bash $0 --update"
    rm -f "$SORTED_BASELINE"
    exit 1
fi

FIXED=$(comm -23 "$SORTED_BASELINE" <(echo "$CURRENT") || true)
if [ -n "$FIXED" ]; then
    echo "ℹ️  $(echo "$FIXED" | grep -c .) baselined error(s) no longer present. Tighten it: bash $0 --update"
fi

rm -f "$SORTED_BASELINE"
echo "✅ MyPy: no new type errors ($(grep -c . < "$BASELINE") known, see $BASELINE)"
exit 0
