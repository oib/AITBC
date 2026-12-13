#!/bin/bash
# pre-commit / CI guard: cli docs must match the live command tree.
#
# Running the full pytest suite just for these two tests is heavy, so this
# script runs the focused pair and then checks that the generator would not
# rewrite the docs. Either guard alone could miss a case; together they cover
# both the test assertions and the generation contract.
#
# #4638: the four checks are independent and every --check mode is read-only,
# so they run concurrently — sequentially they cost ~12s of silent pre-push
# time, bounded by the slowest single check (~6s) in parallel.

set -euo pipefail

REPO_DIR="$(cd "$(dirname "$0")/../.." && pwd)"
cd "$REPO_DIR"

# Shared resolution: $PYTHON env, checkout venv, then main-checkout venv —
# a PATH python3 without repo deps would silently check nothing in a worktree.
PYTHON="$("$(dirname "${BASH_SOURCE[0]}")/repo-python.sh")" || exit 1

LOGDIR="$(mktemp -d)"
trap 'rm -rf "$LOGDIR"' EXIT

"$PYTHON" -m pytest -q tests/test_cli_docs_sync.py tests/test_syspath_hygiene.py \
  >"$LOGDIR/cli-docs-tests.log" 2>&1 &
p_tests=$!
"$PYTHON" scripts/generate_cli_docs.py --check >"$LOGDIR/generate-cli-docs.log" 2>&1 &
p_gen_docs=$!
"$PYTHON" scripts/docs/gen_doc_mesh.py --check >"$LOGDIR/doc-mesh.log" 2>&1 &
p_mesh=$!
"$PYTHON" scripts/docs/gen_cli_command_docs.py --check >"$LOGDIR/cli-command-pages.log" 2>&1 &
p_pages=$!

status=0
for entry in "cli doc sync tests|cli-docs-tests|$p_tests" \
             "cli docs generator|generate-cli-docs|$p_gen_docs" \
             "doc-mesh generator|doc-mesh|$p_mesh" \
             "cli-command-pages generator|cli-command-pages|$p_pages"; do
  label="${entry%%|*}"; rest="${entry#*|}"; key="${rest%%|*}"; pid="${rest##*|}"
  if ! wait "$pid"; then
    echo "==> $label FAILED" >&2
    cat "$LOGDIR/$key.log" >&2 || true
    status=1
  fi
done
exit "$status"
