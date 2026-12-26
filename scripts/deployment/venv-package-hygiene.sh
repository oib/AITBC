#!/usr/bin/env bash
# venv-package-hygiene.sh — the removal/report half of dependency management (#5330).
#
# pip install only ever adds or upgrades. A package dropped from the
# requirements stays installed in every venv indefinitely (orjson did,
# fleet-wide, after #5325 excised it — FastAPI kept loading it simply
# because it was present). This script runs at the end of the deploy's
# install step and does two things:
#
#   1. REMOVAL — uninstall every distribution named in
#      scripts/deployment/removed-packages.txt that is present. That file is
#      the deliberate-removal ledger: an entry means "this was excised for
#      cause; it must not remain." Idempotent — an absent package is a skip,
#      not an error.
#   2. DRIFT REPORT — list installed distributions that none of the
#      authoritative requirement sets pin and that are neither toolchain
#      (pip/setuptools/wheel) nor repo-local path/editable installs. Report
#      only, never fatal, never auto-removed: ops tooling installed ad hoc
#      is legitimate, but it should be visible.
#
# Test/inspection overrides (the scratch-dir discipline — never point the
# script at a real venv from a test):
#   HYGIENE_VENV_DIR       venv to inspect (default: $AITBC_ROOT/venv)
#   HYGIENE_REQUIREMENTS   space-separated requirement files forming the
#                          allowed set (default: the profile export under
#                          .requirements/ plus requirements*.txt)
#   HYGIENE_REMOVED_LIST   removal ledger (default: removed-packages.txt
#                          next to this script)
#   HYGIENE_REPORT_ONLY=1  report what would be removed, uninstall nothing
#
# Exit status: 0 when nothing failed; 1 when the venv is unusable or a
# removal failed. Drift never affects the exit status — it is a report.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
AITBC_ROOT="${AITBC_ROOT:-$(cd "$SCRIPT_DIR/../.." && pwd)}"
VENV_DIR="${HYGIENE_VENV_DIR:-$AITBC_ROOT/venv}"
REMOVED_LIST="${HYGIENE_REMOVED_LIST:-$SCRIPT_DIR/removed-packages.txt}"
REPORT_ONLY="${HYGIENE_REPORT_ONLY:-0}"

log()     { echo "[venv-hygiene] $*"; }
warning() { echo "[venv-hygiene] WARNING: $*" >&2; }

if [ ! -x "$VENV_DIR/bin/python" ]; then
    warning "no usable venv python at $VENV_DIR/bin/python — nothing to inspect"
    exit 1
fi

PIP=("$VENV_DIR/bin/python" -m pip)

# Canonical distribution-name form: lowercase, runs of -_. collapsed to -.
canon() { tr 'A-Z' 'a-z' <<< "$1" | tr '_.' '--'; }

# ---------------------------------------------------------------------------
# 1. Deliberate removals
# ---------------------------------------------------------------------------
removal_failures=0
if [ -f "$REMOVED_LIST" ]; then
    while IFS= read -r line; do
        name="${line%%#*}"; name="$(echo "$name" | xargs 2>/dev/null || true)"
        [ -z "$name" ] && continue
        if "${PIP[@]}" show "$name" >/dev/null 2>&1; then
            if [ "$REPORT_ONLY" = "1" ]; then
                log "would uninstall $name (present, report-only)"
            elif "${PIP[@]}" uninstall -y "$name" >/dev/null 2>&1; then
                log "uninstalled $name (excised — see removed-packages.txt)"
            else
                warning "pip uninstall $name failed"
                removal_failures=$((removal_failures + 1))
            fi
        else
            log "skip $name (not installed)"
        fi
    done < "$REMOVED_LIST"
else
    log "no removal ledger at $REMOVED_LIST — nothing to remove"
fi

# ---------------------------------------------------------------------------
# 2. Drift report
# ---------------------------------------------------------------------------
if [ -n "${HYGIENE_REQUIREMENTS:-}" ]; then
    req_files="$HYGIENE_REQUIREMENTS"
else
    req_files=""
    for f in "$AITBC_ROOT"/.requirements/requirements-*.txt* \
             "$AITBC_ROOT"/requirements.txt \
             "$AITBC_ROOT"/requirements-dev.txt; do
        [ -f "$f" ] && req_files="$req_files $f"
    done
fi

# Allowed names: everything any authoritative requirement set pins.
allowed="$(mktemp)"
: > "$allowed"
for f in $req_files; do
    # Strip version pins, extras, markers, direct refs, editable/path lines.
    grep -vE '^\s*(#|-e|--|$)' "$f" 2>/dev/null \
        | sed -E 's/^\s*([A-Za-z0-9_.-]+).*/\1/' \
        | while read -r n; do canon "$n"; done >> "$allowed" || true
done
sort -u "$allowed" -o "$allowed"

# Toolchain floats deliberately (install-profiles.sh filters it out of the
# export for the same reason) — never drift.
for t in pip setuptools wheel; do canon "$t"; done >> "$allowed"
sort -u "$allowed" -o "$allowed"

drift="$(mktemp)"
"${PIP[@]}" freeze 2>/dev/null | while IFS= read -r line; do
    [ -z "$line" ] && continue
    # Repo-local path/editable installs reference the checkout — they are the
    # deployment itself, never drift.
    case "$line" in
        *"$AITBC_ROOT"*) continue ;;
    esac
    case "$line" in
        "#egg="*|-e\ *) name="${line##*egg=}"; name="${name%%&*}" ;;
        *" @ "*)        name="${line%% @ *}" ;;
        *==*)           name="${line%%==*}" ;;
        *)              continue ;;
    esac
    cname="$(canon "$name")"
    [ -z "$cname" ] && continue
    if ! grep -qxF "$cname" "$allowed"; then
        echo "$line"
    fi
done > "$drift" || true

if [ -s "$drift" ]; then
    warning "installed distributions no requirement set pins (report only — deliberate ops tooling is legitimate, everything else wants a look):"
    while IFS= read -r d; do warning "  drift: $d"; done < "$drift"
else
    log "no drift — every installed distribution is pinned, toolchain, or repo-local"
fi

rm -f "$allowed" "$drift"

if [ "$removal_failures" -gt 0 ]; then
    exit 1
fi
exit 0
