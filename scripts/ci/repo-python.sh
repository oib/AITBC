#!/bin/bash
# Resolve the repo python for hook/CI scripts. Prints the interpreter on stdout;
# on failure prints a single stderr line naming PYTHON and exits 1.
#
# Order — first runnable candidate wins:
#   1. $PYTHON env (validated the same way, then trusted)
#   2. <checkout>/venv/bin/python
#   3. the main checkout's venv/bin/python — `git rev-parse --git-common-dir`
#      points at the main clone's .git even inside a linked worktree, so its
#      dirname is the checkout root that holds the reference venv
#
# A candidate must be executable AND actually run Python — a dangling venv
# symlink falls through. There is deliberately no unconditional python3
# fallback: a dependency-poor interpreter turns a hook's "ran" into "checked
# nothing" downstream (mypy/ruff absent, empty output, green-looking skip). The
# explicit opt-in for a system interpreter is `PYTHON=python3` — it stays step 1.
#
# #5144: scratch clones (verification checkouts with no venv and no main-clone
# relationship) hard-failed every hook even when the host python3 was perfectly
# usable. Callers may now name the modules they depend on as arguments; when
# they do, step 4 probes `python3` on PATH and accepts it only when it imports
# every named module — the right-deps check is what licensing the fallback
# means. Callers that pass nothing keep the exact pre-#5144 behavior.
#
# Call sites: PYTHON="$("$(dirname "${BASH_SOURCE[0]}")/repo-python.sh" [module ...])" || exit 1
set -euo pipefail

_runs() {
    # Bare names (the documented PYTHON=python3 opt-in) resolve via PATH —
    # [ -x name ] is false for them even though they run.
    local cand="$1"
    case "$cand" in
        */*) ;;
        *) cand="$(command -v "$cand" 2>/dev/null || true)" ;;
    esac
    [ -n "$cand" ] && [ -x "$cand" ] && "$cand" -c 'import sys' >/dev/null 2>&1
}

if [ -n "${PYTHON:-}" ]; then
    if _runs "$PYTHON"; then
        printf '%s\n' "$PYTHON"
        exit 0
    fi
    echo "repo-python: PYTHON='$PYTHON' is not runnable — fix it or unset it." >&2
    exit 1
fi

tried=""
_try() {
    # -n guard keeps "$top/venv/bin/python" out of the list when git failed.
    [ -n "$1" ] || return 1
    case " $tried " in
        *" $1 "*) return 1 ;;
    esac
    tried="$tried $1"
    if _runs "$1"; then
        printf '%s\n' "$1"
        return 0
    fi
    return 1
}

top="$(git rev-parse --show-toplevel 2>/dev/null || true)"
if [ -n "$top" ] && _try "$top/venv/bin/python"; then
    exit 0
fi

common="$(git rev-parse --git-common-dir 2>/dev/null || true)"
if [ -n "$common" ]; then
    # Relative in a normal clone, absolute in a worktree — absolutize first.
    common_abs="$(cd "$common" 2>/dev/null && pwd -P || true)"
    if [ -n "$common_abs" ] && _try "$(dirname "$common_abs")/venv/bin/python"; then
        exit 0
    fi
fi

# Step 4 (#5144): deps-validated python3-on-PATH fallback — only when the
# caller named its required modules. A python3 that cannot import them is not
# a usable interpreter for this hook, so the rejection is recorded for the
# failure message rather than silently skipped.
python3_rejection=""
if [ "$#" -gt 0 ]; then
    py3="$(command -v python3 2>/dev/null || true)"
    if [ -n "$py3" ] && [ -x "$py3" ]; then
        missing=""
        for mod in "$@"; do
            if ! "$py3" -c "import $mod" >/dev/null 2>&1; then
                missing="$missing $mod"
            fi
        done
        if [ -z "$missing" ]; then
            printf '%s\n' "$py3"
            exit 0
        fi
        python3_rejection=" python3($py3) rejected: missing modules:${missing}."
    else
        python3_rejection=" no python3 on PATH."
    fi
fi

echo "repo-python: no runnable repo python found — set PYTHON=<interpreter> (checked:${tried:- } none).${python3_rejection}" >&2
exit 1
