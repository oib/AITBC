#!/bin/bash
# Coverage-floor ratchet for the money/consensus paths (#1860 Phase 7 Tier-2).
#
# Same "baseline + gate the delta" mechanism as check-c901-ratchet.sh, applied
# to coverage.py percent_covered per file. A file whose measured coverage drops
# below its floor in scripts/ci/coverage-baseline.txt fails the gate. Floors are
# the measured values rounded DOWN to the integer, so sub-percent noise cannot
# trip it. When coverage legitimately improves, regenerate:
#
#   scripts/ci/check-coverage-ratchet.sh --update
#
# WHAT IS MEASURED (full app suites — do NOT reintroduce a -k name filter):
#
#   Run A — ALL of apps/blockchain-node/tests against the blockchain-node
#   critical-path packages:
#
#     PYTHONPATH=apps/blockchain-node/src:packages/py/aitbc-sdk/src:packages/py/aitbc-crypto/src:apps/coordinator-api/src \
#       $PYTHON -m pytest apps/blockchain-node/tests \
#       --cov=aitbc_chain.consensus --cov=aitbc_chain.cross_chain \
#       --cov=aitbc_chain.state --cov=aitbc_chain.contracts.escrow \
#       --cov=aitbc_chain.rpc.escrow_routes -q
#
#   Run B — ALL of apps/coordinator-api/tests, appended onto Run A's
#   .coverage data so the JSON report is the UNION of both runs
#   (pytest-cov --cov-append):
#
#     $PYTHON -m pytest apps/coordinator-api/tests \
#       --cov=aitbc_chain.consensus --cov=aitbc_chain.cross_chain \
#       --cov=aitbc_chain.state --cov=aitbc_chain.contracts.escrow \
#       --cov=aitbc_chain.rpc.escrow_routes --cov=coordinator_api.contexts.payments \
#       --cov-append --cov-report=json:<tmp>/coverage.json -q
#
#   WHY NO -k: the floors in coverage-baseline.txt were measured on the full
#   app suites. A -k name filter silently deselects dedicated tests whose
#   module names lack the tokens — test_liquidity*.py, test_pbft*.py,
#   test_apply_parity.py on the node side; test_provider_binding.py,
#   test_settlement_reconciler.py, test_zk_refund_sweeper.py on the
#   coordinator side — so measured coverage fell far below floors that the
#   same code legitimately holds when its tests actually run. Any test in
#   the suite can touch the measured packages, so the derived selection is
#   the whole suite, not a hand-maintained keyword list.
#
#   pytest's own pythonpath config (pyproject.toml
#   [tool.pytest.ini_options]) puts the app src dirs on sys.path; the
#   explicit PYTHONPATH below repeats them plus the editable-package src
#   dirs so the script also works when invoked outside the repo's pytest
#   config resolution.
#
#   Runtime is well above the old filtered run (the -k selection was
#   ~8.5 min / 2781 tests on node2; the full suite is several times that).
#   That is why this is wired into run-suite-manual.sh / ci.yml as a
#   check, NOT into pre-commit.
#
# A nonzero pytest exit does NOT by itself fail this gate — test redness is
# gated by the suite runs; coverage floors are the delta this ratchet owns.
# But if pytest dies before writing the JSON report the script fails closed.
#
# Gate semantics live in scripts/ci/coverage_ratchet_gate.py (#3197):
#   - a floored file dropping below its floor FAILS (unchanged),
#   - a baseline floor whose file is no longer measured (STALE) FAILS —
#     floors must not expire silently,
#   - a measured file inside the money/consensus scope with NO floor FAILS —
#     the c901/module-size splits shipped measured modules with no enforced
#     coverage while the ratchet only warned,
#   - a measured file outside the scope still only warns.
set -euo pipefail
REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
cd "$REPO_ROOT"
BASELINE="scripts/ci/coverage-baseline.txt"

PYTHON="$("$(dirname "${BASH_SOURCE[0]}")/repo-python.sh")" || exit 1

# pytest-cov + coverage must exist — a missing plugin makes --cov a hard
# pytest error anyway, but check up front for a clear message (#981 pattern:
# "checked nothing" must never read as green).
if ! "$PYTHON" -c 'import pytest_cov, coverage' >/dev/null 2>&1; then
  echo "coverage ratchet: pytest-cov/coverage not importable for '$PYTHON'." >&2
  echo "   This check measured nothing; that is not a pass." >&2
  echo "   Install: $PYTHON -m pip install -r requirements-dev.txt" >&2
  echo "   Or set PYTHON=/opt/aitbc/venv/bin/python." >&2
  exit 1
fi

COV_PKGS="aitbc_chain.consensus aitbc_chain.cross_chain aitbc_chain.state aitbc_chain.contracts.escrow aitbc_chain.rpc.escrow_routes"
COV_ARGS=()
for pkg in $COV_PKGS; do COV_ARGS+=(--cov="$pkg"); done

# Money/consensus scope for the gate (#3197): every measured file under one
# of these repo-relative prefixes (or exactly equal to a non-'/' entry, for
# --cov targets that name a single module) MUST carry a floor in
# coverage-baseline.txt; a measured file outside the scope only warns.
# Kept in sync with COV_PKGS by hand — a --cov target added without a scope
# entry degrades to warn-only, never to a silent pass.
NODE_SRC="apps/blockchain-node/src"
COORD_SRC="apps/coordinator-api/src"
COV_SCOPE_PREFIXES=(
  "$NODE_SRC/aitbc_chain/consensus/"
  "$NODE_SRC/aitbc_chain/cross_chain/"
  "$NODE_SRC/aitbc_chain/state/"
  "$NODE_SRC/aitbc_chain/contracts/escrow.py"
  "$NODE_SRC/aitbc_chain/rpc/escrow_routes.py"
  "$COORD_SRC/coordinator_api/contexts/payments/"
)

WORK="$(mktemp -d)"
REPORT="$WORK/coverage.json"
trap 'rm -rf "$WORK"; rm -f "$REPO_ROOT"/.coverage "$REPO_ROOT"/.coverage.*' EXIT
# A stale .coverage from an earlier run would silently merge into ours.
rm -f .coverage .coverage.*

export PYTHONPATH="apps/blockchain-node/src:packages/py/aitbc-sdk/src:packages/py/aitbc-crypto/src:apps/coordinator-api/src"

node_rc=0
"$PYTHON" -m pytest apps/blockchain-node/tests \
  "${COV_ARGS[@]}" -q || node_rc=$?

coord_rc=0
"$PYTHON" -m pytest apps/coordinator-api/tests \
  "${COV_ARGS[@]}" --cov=coordinator_api.contexts.payments \
  --cov-append --cov-report=json:"$REPORT" -q || coord_rc=$?

if [ "$coord_rc" -ne 0 ]; then
  echo "coverage ratchet: coordinator-api pytest exited $coord_rc — see output above." >&2
fi
if [ "$node_rc" -ne 0 ]; then
  echo "coverage ratchet: WARNING — blockchain-node suite exited $node_rc (flaky or red tests still produce coverage data; redness is gated by the suite runs)." >&2
fi
if [ ! -s "$REPORT" ]; then
  echo "coverage ratchet: no coverage JSON produced — the measurement did not run; this is not a pass." >&2
  exit 1
fi

GATE=("$PYTHON" "$REPO_ROOT/scripts/ci/coverage_ratchet_gate.py"
  --report "$REPORT" --baseline "$BASELINE")
for prefix in "${COV_SCOPE_PREFIXES[@]}"; do
  GATE+=(--scope-prefix "$prefix")
done

if [ "${1:-}" = "--update" ]; then
  "${GATE[@]}" --update
  exit 0
fi

"${GATE[@]}"
