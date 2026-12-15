#!/bin/bash
# Install the repo-local path packages into a venv, and prove they import.
#
# These packages are not on any index. They are consumed as ordinary top-level
# imports (aitbc_crypto, aitbc_sdk, aitbc_errors, ...) by the CLI, the services
# and by `aitbc/exceptions.py` itself -- so a venv missing them does not fail at
# install time, it fails at request time.
#
# Two things this script exists to guarantee:
#
#   1. ORDER INDEPENDENCE. aitbc-sdk depends on aitbc-crypto and aitbc-errors,
#      neither of which is published. Installing one package at a time only
#      works if the loop happens to reach the dependencies first -- which today
#      it does, purely because "aitbc-crypto" and "aitbc-errors" sort before
#      "aitbc-sdk". Rename or add a package and that silently stops being true.
#      Passing every package to a SINGLE pip invocation makes them candidates
#      for one resolution, so order stops mattering.
#
#   2. LOUD FAILURE. The previous inline loop ran pip with `>/dev/null 2>&1`
#      and downgraded any failure to a warning, so a node could finish setup
#      "successfully" and then break on first import. Here a failure is fatal
#      and prints what pip actually said.
#
# Usage: install-path-packages.sh [VENV_DIR]     (default: <repo>/venv)
#
# AITBC_EXTRA_VENVS (space-separated) names additional venvs that should
# receive the same install -- e.g. a dedicated MCP-server venv on a host that
# also runs update.sh. Each extra venv is processed after VENV_DIR; a failure
# in any of them fails the script.

set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
VENV_DIR="${1:-$REPO_ROOT/venv}"

# Discover rather than hardcode, so a new package under packages/py is picked
# up without editing this list.
pkg_dirs=()
for d in "$REPO_ROOT/packages/aitbc-shared" "$REPO_ROOT/packages/py"/*; do
    [ -f "$d/pyproject.toml" ] && pkg_dirs+=("$d")
done

if [ ${#pkg_dirs[@]} -eq 0 ]; then
    echo "[ERROR] No path packages found under $REPO_ROOT/packages." >&2
    exit 1
fi

install_into() {
    local venv="$1"
    # Use `python -m pip`, not venv/bin/pip: the console script carries an
    # absolute shebang, and on hosts whose venv was built from a since-deleted
    # build cache that shebang points at a missing interpreter ("cannot
    # execute: required file not found"). The module entry point has no such
    # dependency.
    local py="$venv/bin/python"

    if [ ! -x "$py" ]; then
        echo "[ERROR] No interpreter at $py -- create the venv first." >&2
        return 1
    fi

    echo "[INFO] Installing the root package plus ${#pkg_dirs[@]} path packages into $venv"
    local d
    echo "         aitbc (repo root)"
    for d in "${pkg_dirs[@]}"; do echo "         $(basename "$d")"; done

    # Include the root project in the editable refresh: requirements.txt and
    # install-profiles.sh now install it as part of the dependency graph, and
    # leaving it non-editable here would reintroduce the same stale-cache path
    # problem this script exists to repair for the packages/py editables.
    local pip_args=(-e "$REPO_ROOT")
    for d in "${pkg_dirs[@]}"; do pip_args+=(-e "$d"); done

    # One invocation, output NOT swallowed, exit status honoured. --no-deps is
    # deliberate: root metadata references the local path deps as ordinary
    # direct URLs, while this script installs those same projects editable;
    # pip treats that as a direct-reference conflict in one resolver run. The
    # external dependency tier is requirements.txt/install-profiles.sh's job —
    # this script only rewrites the repo-local projects as editable.
    if ! "$py" -m pip install --no-deps "${pip_args[@]}"; then
        echo "[ERROR] pip failed to install the path packages into $venv (see output above)." >&2
        return 1
    fi

    # aitbc#4730 NODE-HUB-REGISTER-IMPORT-1: `aitbc node hub register|
    # unregister` lazily import aitbc_chain.network.{hub_discovery,
    # hub_manager} from apps/blockchain-node/src — a service tree, not a
    # packages/py project, so pip never installs it and the CLI died with a
    # bare "No module named 'aitbc_chain'" on every node. Expose the src dir
    # via a path .pth (the same mechanism as aitbc-agent-core's .pth) so the
    # import resolves in every venv this script prepares. Third-party deps
    # (pydantic-settings, httpx, redis) are already CLI requirements.
    local site_packages
    site_packages=$("$py" -c "import sysconfig; print(sysconfig.get_paths()['purelib'])")
    printf '%s\n' "$REPO_ROOT/apps/blockchain-node/src" > "$site_packages/aitbc-chain-node-src.pth"

    # Installing is not the same as importing. Derive the module names from
    # what is actually on disk -- the directory name is not always the module
    # name (packages/py/aitbc-agent-sdk ships a package called aitbc_agent).
    #
    # Run the check from the repo root, because that is how the services run.
    # packages/aitbc-shared is checked but not fatal: it imports the ROOT
    # `aitbc` package (aitbc_shared/core/config.py -> aitbc.constants) and
    # pydantic_settings without declaring either, so it cannot import until
    # requirements.txt is in place. That is a pre-existing layering defect in
    # aitbc-shared, not a fault in this install -- so it warns with the reason
    # rather than failing setup.
    echo "[INFO] Verifying imports"
    local failed=0
    for d in "${pkg_dirs[@]}"; do
        local src="$d/src"
        [ -d "$src" ] || src="$d"
        local optional=0
        [ "$(basename "$d")" = "aitbc-shared" ] && optional=1
        local mod_dir mod
        for mod_dir in "$src"/*/; do
            mod="$(basename "$mod_dir")"
            case "$mod" in *.egg-info|__pycache__) continue ;; esac
            [ -f "$mod_dir/__init__.py" ] || continue
            if (cd "$REPO_ROOT" && "$py" -c "import $mod") >/dev/null 2>&1; then
                echo "         OK       $mod"
            elif [ "$optional" -eq 1 ]; then
                echo "         SKIPPED  $mod (needs the root aitbc package + requirements.txt)"
            else
                echo "         FAILED   $mod" >&2
                (cd "$REPO_ROOT" && "$py" -c "import $mod") 2>&1 | tail -3 >&2
                failed=1
            fi
        done
    done

    if [ "$failed" -ne 0 ]; then
        echo "[ERROR] Path packages installed into $venv but do not import (see errors above)." >&2
        return 1
    fi

    # The .pth above must actually deliver the imports the CLI needs. Warn
    # rather than fail: minimal extra venvs (AITBC_EXTRA_VENVS, e.g. a
    # dedicated MCP venv) may legitimately lack pydantic-settings and never
    # run `node hub` — hub.py reports the missing package cleanly there.
    if (cd "$REPO_ROOT" && "$py" -c "import aitbc_chain.network.hub_manager, aitbc_chain.network.hub_discovery") >/dev/null 2>&1; then
        echo "         OK       aitbc_chain.network.hub_{manager,discovery} (.pth)"
    else
        echo "         WARN     aitbc_chain.network.hub_{manager,discovery} not importable in $venv — 'node hub register|unregister' will refuse cleanly" >&2
    fi

    echo "[OK] Path packages installed and importable in $venv."
}

install_into "$VENV_DIR"

extras_failed=0
# Intentionally unquoted: space-separated list.
for extra in ${AITBC_EXTRA_VENVS:-}; do
    install_into "$extra" || extras_failed=1
done

if [ "$extras_failed" -ne 0 ]; then
    echo "[ERROR] One or more AITBC_EXTRA_VENVS installs failed (see errors above)." >&2
    exit 1
fi
