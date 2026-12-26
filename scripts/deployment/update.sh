#!/bin/bash

# ============================================================================
# AITBC Update Script
# ----------------------------------------------------------------------------
# Safely updates an already-installed AITBC node after `git pull`.
#
# This is the update counterpart to setup.sh. It is idempotent and safe to
# run after every pull. It performs:
#   1. Trigger pre-update backup (aitbc-backup.service)
#   2. git pull (with stash safety for local changes)
#   3. Sync Python venv (reinstall requirements + CLI)
#   4. Relink systemd unit files (role-aware, via link-systemd.sh)
#   5. daemon-reload + enable services for this role
#   6. Run Alembic DB migrations for all services with alembic.ini, each with its own
#      /etc/aitbc/aitbc-<svc>.env and with the service stopped for the duration.
#      blockchain-node is skipped unless DATABASE_URL is given: it has one database per
#      island and its Alembic default points at a file no node uses.
#   7. Restart all aitbc services
#   8. Run health check
#   9. Print summary + manual follow-up reminders
#  10. Fast-forward the aitbc-ops companion checkout when present
#      (best-effort: every failure warns and continues — the product update
#      is never held hostage by ops-repo state)
#
# Usage:
#   sudo /opt/aitbc/scripts/deployment/update.sh
#   sudo /opt/aitbc/scripts/deployment/update.sh --no-pull     # skip product git pull
#                                                            # (the aitbc-ops checkout is
#                                                            #  still refreshed — it is a
#                                                            #  different repo)
#   sudo /opt/aitbc/scripts/deployment/update.sh --no-restart  # skip service restart
#   sudo /opt/aitbc/scripts/deployment/update.sh --no-migrate  # skip DB migrations
#   sudo /opt/aitbc/scripts/deployment/update.sh --skip-backup # skip pre-update backup
#   sudo /opt/aitbc/scripts/deployment/update.sh --require-backup # abort if the
#                                                            # pre-update backup
#                                                            # cannot complete
#   sudo /opt/aitbc/scripts/deployment/update.sh --gitea       # pull from the canonical Gitea repo
#   sudo /opt/aitbc/scripts/deployment/update.sh --remote URL  # override git remote
#   sudo /opt/aitbc/scripts/deployment/update.sh --deploy-manifest MANIFEST.json
#                                                            # require a signed
#                                                            # aitbc-deploy-manifest/v1
#                                                            # for the incoming commit
#   sudo /opt/aitbc/scripts/deployment/update.sh --at <sha>  # fleet rollout pin
#                                                            # (ff to this commit,
#                                                            # not latest main)
#   AITBC_DEPLOY_SHA=<sha> — same pin; see docs/deployment/fleet-rollout-checklist.md
#
# Deploy manifest (aitbc#4711 DEPLOY-MANIFEST-SIGN-1):
#   --deploy-manifest <path> or AITBC_DEPLOY_MANIFEST points at a signed
#   aitbc-deploy-manifest/v1 JSON. The gate verifies it against FETCH_HEAD
#   before merge: --commit binds the manifest to the incoming sha, --host to
#   this node (unscoped manifests pass with a NOTE). Mode via
#   AITBC_DEPLOY_MANIFEST_MODE=off|warn|require (default warn — annotate,
#   never block; require fails closed). Optional pins:
#   AITBC_DEPLOY_MANIFEST_SIGNER (trusted signer override),
#   AITBC_DEPLOY_MANIFEST_ARTIFACT (re-hash a file artifact),
#   AITBC_DEPLOY_MANIFEST_TARGET (require target.scope). Unset manifest =
#   previous behaviour exactly.
#
# Prerequisites:
#   - Node already set up via setup.sh
#   - /etc/aitbc/node.env and/or /etc/aitbc/blockchain.env present
#
# Git remote:
#   Defaults to `origin` (which setup.sh sets to the public GitHub mirror by default,
#   or to the canonical Gitea URL when --gitea is used).
#   GitHub is `github`; the canonical Gitea source is `gitea` (or `origin` when --gitea
#   was used for the initial clone).
#   Override with --gitea, --remote <name|url>, or AITBC_GIT_REMOTE env var.
# ============================================================================

set -u  # error on unset vars; do NOT use -e (we want to continue past soft failures)
set -o pipefail
# pipefail is new here and is not a behaviour change. Without `set -e` a pipeline's status
# only matters where it is tested, and this script tests four: two are `systemctl ... |
# grep -q`, where a failing systemctl produces no output and the grep fails anyway, and the
# other two are `||` between commands rather than pipelines. Until V23-79 the only
# `set -o pipefail` in this file sat inside the migration subshell, which has moved to
# run-migrations.sh; this replaces it at the top rather than losing it.

AITBC_ROOT="${AITBC_ROOT:-/opt/aitbc}"
AITBC_OPS_ROOT="${AITBC_OPS_ROOT:-/opt/aitbc-ops}"
VENV_DIR="$AITBC_ROOT/venv"
NODE_ENV_FILE="${AITBC_NODE_ENV_FILE:-/etc/aitbc/node.env}"
BLOCKCHAIN_ENV_FILE="${AITBC_BLOCKCHAIN_ENV_FILE:-/etc/aitbc/blockchain.env}"
AITBC_ETC_DIR="${AITBC_ETC_DIR:-/etc/aitbc}"
RESTARTED_SERVICES=()
ACTIVE_SYSTEMD_DIR="${AITBC_SYSTEMD_DIR:-/etc/systemd/system}"
HEALTH_CHECK_SCRIPT="$AITBC_ROOT/scripts/monitoring/health_check.sh"
LINK_SYSTEMD_SCRIPT="$AITBC_ROOT/scripts/utils/link-systemd.sh"
INSTALL_PROFILES_SCRIPT="$AITBC_ROOT/scripts/deployment/install-profiles.sh"
RUN_MIGRATIONS_SCRIPT="$AITBC_ROOT/scripts/deployment/run-migrations.sh"
SYSTEMD_ENV_SCRIPT="$AITBC_ROOT/scripts/utils/systemd-env.sh"

# DEPLOY-FETCH-UNSIGNED-HTTP-1 (#4094): shared plaintext-http refusal and
# commit-signature verification for every git fetch/merge this script runs.
# Sourced so tests can drive do_git_pull without executing main.
_GIT_UPDATE_GUARD="$(cd "$(dirname "${BASH_SOURCE[0]:-$0}")" && pwd)/git-update-guard.sh"
# shellcheck source=git-update-guard.sh
. "$_GIT_UPDATE_GUARD"

# Public mirror. The canonical Gitea URL is operator-private and is not
# published in the repo: resolve it per run via --gitea <url>,
# AITBC_GITEA_REMOTE, or the repo's own `gitea`/`origin` remotes. A
# gitea.invalid value is a public-scrub placeholder and can never work.
GITHUB_REMOTE="https://github.com/oib/AITBC.git"
GITEA_REMOTE="${AITBC_GITEA_REMOTE:-}"

# Git remote to pull from. setup.sh sets `origin` to whichever source was used
# (GitHub by default, or Gitea with --gitea). Override with --gitea, --remote
# <name|url>, or AITBC_GIT_REMOTE.
GIT_REMOTE="${AITBC_GIT_REMOTE:-origin}"
GITEA_REMOTE_ARG=""

# Signed deploy-manifest gate (aitbc#4711): --deploy-manifest overrides
# AITBC_DEPLOY_MANIFEST; mode defaults to warn.
DEPLOY_MANIFEST_PATH="${AITBC_DEPLOY_MANIFEST:-}"
DEPLOY_MANIFEST_MODE="${AITBC_DEPLOY_MANIFEST_MODE:-warn}"

# Fleet rollout pin (#5303): merge ff-only to this commit instead of FETCH_HEAD.
DEPLOY_TARGET_SHA="${AITBC_DEPLOY_SHA:-}"

# Flags
DO_PULL=true
DO_RESTART=true
DO_BACKUP=true
DO_MIGRATE=true
REQUIRE_BACKUP=false

# Colors
RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
BLUE='\033[0;34m'
NC='\033[0m'

log()     { echo -e "${BLUE}[$(date +'%H:%M:%S')]${NC} $*"; }
success() { echo -e "${GREEN}[$(date +'%H:%M:%S')] ✓${NC} $*"; }
warning() { echo -e "${YELLOW}[$(date +'%H:%M:%S')] ⚠${NC} $*" >&2; }
error()   { echo -e "${RED}[$(date +'%H:%M:%S')] ✗${NC} $*" >&2; }

# Durable per-host deploy log — the audit trail the R10 per-pull evidence gap
# lacks. One append-only line per run: who/when/args, exit code, and the
# before→after commit. Set AITBC_DEPLOY_LOG to override the location.
DEPLOY_LOG="${AITBC_DEPLOY_LOG:-/var/log/aitbc/deploys.log}"
DEPLOY_START_SHA=""
DEPLOY_ARGS=""

record_deploy() {
    local exit_code=$?
    local end_sha
    end_sha=$(git -C "$AITBC_ROOT" rev-parse --short HEAD 2>/dev/null || echo "?")
    mkdir -p "$(dirname "$DEPLOY_LOG")" 2>/dev/null || true
    printf '%s host=%s user=%s args="%s" sha=%s->%s exit=%s\n' \
        "$(date -u +%Y-%m-%dT%H:%M:%SZ)" \
        "$(hostname -s 2>/dev/null || hostname)" \
        "${SUDO_USER:-$(whoami)}" \
        "$DEPLOY_ARGS" "$DEPLOY_START_SHA" "$end_sha" "$exit_code" \
        >> "$DEPLOY_LOG" 2>/dev/null || true
}

# Record warnings/errors for an end-of-run agent follow-up block.
__update_agent_followup_path="$AITBC_ROOT/scripts/utils/agent_followup.sh"
if [ -f "$__update_agent_followup_path" ]; then
    # shellcheck disable=SC1090
    source "$__update_agent_followup_path"
    agent_followup_init

    __update_warning() {
        agent_record_warning "$*"
        echo -e "${YELLOW}[$(date +'%H:%M:%S')] ⚠${NC} $*" >&2
    }
    __update_error() {
        agent_record_error "$*"
        echo -e "${RED}[$(date +'%H:%M:%S')] ✗${NC} $*" >&2
    }
    warning() { __update_warning "$@"; }
    error()   { __update_error "$@"; }

    # update.sh intentionally does not use set -e, so catch explicit exit(1) paths.
    __update_exit_trap() {
        local exit_code=$?
        if [ "$exit_code" -ne 0 ]; then
            agent_record_error "update.sh exited with code $exit_code"
            agent_print_followup
        fi
    }
    trap '__update_exit_trap' EXIT
fi

# Detect if an NVIDIA GPU is present and accessible via nvidia-smi.
# Sets DETECTED_HARDWARE to "gpu" or "nogpu".
# Sets GPU_NAME and GPU_COUNT if a GPU is detected.
# Usage: detect_gpu; echo "$DETECTED_HARDWARE $GPU_NAME"
detect_gpu() {
    GPU_NAME=""
    GPU_COUNT=0
    DETECTED_HARDWARE="nogpu"
    if command -v nvidia-smi >/dev/null 2>&1 && nvidia-smi --query-gpu=name --format=csv,noheader >/dev/null 2>&1; then
        GPU_NAME=$(nvidia-smi --query-gpu=name --format=csv,noheader 2>/dev/null | head -1)
        GPU_COUNT=$(nvidia-smi --query-gpu=count --format=csv,noheader,nounits 2>/dev/null | head -1)
        GPU_COUNT="${GPU_COUNT:-1}"
        DETECTED_HARDWARE="gpu"
    fi
}

# ----------------------------------------------------------------------------
# Parse arguments
# ----------------------------------------------------------------------------
parse_args() {
    local use_gitea=false

    while [ $# -gt 0 ]; do
        case "$1" in
            --no-pull)    DO_PULL=false; shift ;;
            --no-restart) DO_RESTART=false; shift ;;
            --no-migrate) DO_MIGRATE=false; shift ;;
            --skip-backup) DO_BACKUP=false; shift ;;
            --require-backup) REQUIRE_BACKUP=true; shift ;;
            --remote)     GIT_REMOTE="$2"; shift 2 ;;
            --deploy-manifest) DEPLOY_MANIFEST_PATH="$2"; shift 2 ;;
            --at) DEPLOY_TARGET_SHA="$2"; shift 2 ;;
            --gitea)
                use_gitea=true
                if [ $# -gt 1 ] && [[ "$2" != --* ]]; then
                    GITEA_REMOTE_ARG="$2"
                    shift 2
                else
                    GITEA_REMOTE_ARG=""
                    shift
                fi
                ;;
            -h|--help)
                sed -n '3,31p' "$0"
                exit 0
                ;;
            *)
                error "Unknown argument: $1"
                exit 2
                ;;
        esac
    done

    # If --gitea was given and no --remote override was provided, resolve the
    # canonical Gitea source: --gitea <url> arg, then AITBC_GITEA_REMOTE, then
    # the checkout's own `gitea` remote, then `origin` (origin is Gitea on
    # operator nodes). --remote is detected by GIT_REMOTE no longer equaling
    # the default.
    if [ "$use_gitea" = true ] && [ "$GIT_REMOTE" = "${AITBC_GIT_REMOTE:-origin}" ]; then
        if [ -n "$GITEA_REMOTE_ARG" ]; then
            GIT_REMOTE="$GITEA_REMOTE_ARG"
        elif [ -n "$GITEA_REMOTE" ]; then
            GIT_REMOTE="$GITEA_REMOTE"
        else
            GIT_REMOTE=$(git -C "$AITBC_ROOT" remote get-url gitea 2>/dev/null || true)
            if [ -z "$GIT_REMOTE" ]; then
                GIT_REMOTE=$(git -C "$AITBC_ROOT" remote get-url origin 2>/dev/null || true)
            fi
            if [ -z "$GIT_REMOTE" ]; then
                error "--gitea could not resolve a Gitea URL: pass --gitea <url>, set AITBC_GITEA_REMOTE, or configure a gitea/origin remote in $AITBC_ROOT"
                exit 2
            fi
        fi
    fi

    # A resolved .invalid URL is a public-scrub placeholder — DNS can never
    # resolve it. Refuse clearly here instead of dying on git fetch mid-run.
    local effective_url
    effective_url=$(git -C "$AITBC_ROOT" remote get-url "$GIT_REMOTE" 2>/dev/null || printf '%s' "$GIT_REMOTE")
    case "$effective_url" in
        *.invalid*)
            error "Refusing to pull from a scrub-placeholder remote: $effective_url"
            error "Pass --remote <url>, --gitea <url>, or set AITBC_GIT_REMOTE / AITBC_GITEA_REMOTE"
            exit 2
            ;;
    esac

    # #4094: plaintext http fetches of code later executed as root are a
    # MITM → RCE path. Refuse unless deliberately overridden.
    if ! aitbc_git_check_transport "$effective_url" "git remote '$GIT_REMOTE'"; then
        error "Set AITBC_ALLOW_INSECURE_HTTP=1 to override (not recommended)"
        exit 2
    fi
}

# ----------------------------------------------------------------------------
# Pre-flight checks
# ----------------------------------------------------------------------------
check_root() {
    if [ "$(id -u)" -ne 0 ]; then
        error "This script must be run as root (use sudo)"
        exit 1
    fi
}

check_repo() {
    if [ ! -d "$AITBC_ROOT/.git" ]; then
        error "AITBC repository not found at $AITBC_ROOT"
        error "Run setup.sh first, or set AITBC_ROOT"
        exit 1
    fi
    if [ ! -d "$VENV_DIR" ]; then
        error "Virtual environment not found at $VENV_DIR"
        error "Run setup.sh first"
        exit 1
    fi
}

# ----------------------------------------------------------------------------
# Read one key from the node env files with systemd EnvironmentFile semantics.
#
# These files used to be `source`d, which executes them as shell — a value with
# an unquoted space or `#` either errored (swallowed by 2>/dev/null, leaving the
# variable unset) or ran whatever the file contained. systemd itself only parses
# KEY=VALUE lines; systemd-env.sh implements that parse in a subprocess.
#
# Precedence matches the old source order: blockchain.env first, then node.env,
# and an ambient environment value is used when no file sets the key.
# Usage: _env_val KEY [lowercase_alias]
# ----------------------------------------------------------------------------
_env_val() {
    local key="$1" alias="${2:-}" f v="" got=""
    for f in "$BLOCKCHAIN_ENV_FILE" "$NODE_ENV_FILE"; do
        [ -f "$f" ] || continue
        if got=$("$SYSTEMD_ENV_SCRIPT" get "$f" "$key" 2>/dev/null); then
            v="$got"
        elif [ -n "$alias" ] && got=$("$SYSTEMD_ENV_SCRIPT" get "$f" "$alias" 2>/dev/null); then
            v="$got"
        fi
    done
    printf '%s' "${v:-${!key:-}}"
}

# ----------------------------------------------------------------------------
# Load node role from env files (mirrors link-systemd.sh logic)
# Returns: "blockchain_mode:market_role:hardware_profile"
# ----------------------------------------------------------------------------
get_node_role() {
    local blockchain_mode market_role hardware_profile
    # Support both UPPER_CASE and lower_case legacy env files.
    blockchain_mode=$(_env_val BLOCKCHAIN_MODE blockchain_mode)
    market_role=$(_env_val MARKET_ROLE market_role)
    hardware_profile=$(_env_val HARDWARE_PROFILE hardware_profile)

    # Auto-detect GPU via nvidia-smi. If the env file is not set, default to
    # the detected profile. If it is explicitly set to 'nogpu' while a GPU is
    # present, keep the configured value but warn; update.sh should not silently
    # override an explicit operator choice.
    detect_gpu
    if [ -z "$hardware_profile" ]; then
        hardware_profile="$DETECTED_HARDWARE"
        if [ "$DETECTED_HARDWARE" = "gpu" ]; then
            log "GPU detected (${GPU_NAME:-unknown}) — setting HARDWARE_PROFILE=gpu"
        fi
    elif [ "$DETECTED_HARDWARE" = "gpu" ] && [ "$hardware_profile" != "gpu" ]; then
        warning "GPU detected (${GPU_NAME:-unknown}) but HARDWARE_PROFILE=$hardware_profile — keeping nogpu as configured"
    elif [ "$DETECTED_HARDWARE" = "gpu" ]; then
        log "GPU confirmed: ${GPU_NAME:-unknown} (${GPU_COUNT:-1} device(s))"
    fi

    echo "${blockchain_mode:-follower}:${market_role:-customer}:${hardware_profile:-nogpu}"
}

# Detect install-profiles.sh profile name from role (mirrors setup.sh)
get_profile() {
    local role_spec="$1"
    local blockchain_mode="${role_spec%%:*}"
    local rest="${role_spec#*:}"
    local market_role="${rest%%:*}"
    local hardware_profile="${rest##*:}"

    # Map role axes to valid install-profiles.sh profile names:
    #   provider-gpu    — any node with GPU (gets ai-ml.txt with pycuda, torch, etc.)
    #   hub             — hub node without GPU (full install with dev deps)
    #   customer-no-gpu — follower + customer, no GPU (lightweight CLI + wallet)
    #   server-no-gpu   — follower + shop, no GPU (core blockchain services)
    if [ "$hardware_profile" = "gpu" ]; then
        echo "provider-gpu"
    elif [ "$blockchain_mode" = "hub" ]; then
        echo "hub"
    elif [ "$market_role" = "customer" ]; then
        echo "customer-no-gpu"
    else
        echo "server-no-gpu"
    fi
}

# ----------------------------------------------------------------------------
# Step 0: Pre-update backup (trigger aitbc-backup.service)
# ----------------------------------------------------------------------------
run_pre_update_backup() {
    log "Step 0: Triggering pre-update backup..."

    # --require-backup inverts the availability-first degradation: any path
    # that cannot produce a verified backup aborts the update (#3115).
    _backup_fail() {
        if [ "$REQUIRE_BACKUP" = "true" ]; then
            error "$1"
            return 1
        fi
        warning "$1"
        return 0
    }

    if ! systemctl list-unit-files 2>/dev/null | grep -q '^aitbc-backup\.service'; then
        # The backup unit may not have been linked yet (e.g. first update after
        # setup, or after a manual cleanup). Link it on demand so the pre-update
        # backup can run; the full systemd relink still runs in Step 3.
        log "aitbc-backup.service not linked; relinking systemd units..."
        if [ -x "$LINK_SYSTEMD_SCRIPT" ]; then
            "$LINK_SYSTEMD_SCRIPT" >/dev/null 2>&1
            systemctl daemon-reload >/dev/null 2>&1
        fi
    fi

    if ! systemctl list-unit-files 2>/dev/null | grep -q '^aitbc-backup\.service'; then
        _backup_fail "aitbc-backup.service not installed — no pre-update backup possible"
        return $?
    fi

    log "Starting aitbc-backup.service (oneshot)..."
    if systemctl start aitbc-backup.service 2>/dev/null; then
        # Wait for the oneshot to finish (it exits when backup is done)
        log "Waiting for backup to complete..."
        local waited=0
        while systemctl is-active --quiet aitbc-backup.service 2>/dev/null; do
            sleep 2
            waited=$((waited + 2))
            if [ "$waited" -ge 300 ]; then
                _backup_fail "Backup still running after ${waited}s"
                [ "$REQUIRE_BACKUP" = "true" ] && return 1
                warning "Proceeding with update anyway (use --skip-backup to bypass next time)"
                return 0
            fi
        done

        if systemctl is-success --quiet aitbc-backup.service 2>/dev/null \
           || systemctl show -p Result --value aitbc-backup.service 2>/dev/null | grep -q '^success$'; then
            success "Pre-update backup completed"
        else
            _backup_fail "aitbc-backup.service did not report success — check journalctl -u aitbc-backup.service"
            [ "$REQUIRE_BACKUP" = "true" ] && return 1
            warning "Proceeding with update anyway (use --skip-backup to bypass next time)"
        fi
    else
        _backup_fail "Failed to start aitbc-backup.service"
        [ "$REQUIRE_BACKUP" = "true" ] && return 1
        warning "Check: journalctl -u aitbc-backup.service -n 20"
    fi
}

# ----------------------------------------------------------------------------
# Signed deploy-manifest gate (aitbc#4711 DEPLOY-MANIFEST-SIGN-1)
#
# When DEPLOY_MANIFEST_PATH is set the incoming FETCH_HEAD must be attested
# by a signed aitbc-deploy-manifest/v1 before merge. The verifier is the
# repo's own scripts/deployment/verify-deploy-manifest.py — already-deployed
# trusted code, never the incoming tree — run under the node venv (eth_account
# lives there) with python3 fallback. warn annotates and continues; require
# fails closed; off or an unset manifest path skips entirely.
# ----------------------------------------------------------------------------
verify_deploy_manifest() {
    local commit="$1"
    [ "$DEPLOY_MANIFEST_MODE" = "off" ] && return 0
    [ -z "$DEPLOY_MANIFEST_PATH" ] && return 0
    case "$DEPLOY_MANIFEST_MODE" in
        warn|require) ;;
        *)
            warning "AITBC_DEPLOY_MANIFEST_MODE must be off|warn|require (got '$DEPLOY_MANIFEST_MODE') — treating as warn"
            DEPLOY_MANIFEST_MODE=warn
            ;;
    esac

    local verifier="$AITBC_ROOT/scripts/deployment/verify-deploy-manifest.py"
    local py=""
    [ -x "$VENV_DIR/bin/python" ] && py="$VENV_DIR/bin/python"
    [ -z "$py" ] && py="python3"

    local -a margs=(--commit "$commit" --host "$(hostname -s 2>/dev/null || hostname)")
    [ -n "${AITBC_DEPLOY_MANIFEST_ARTIFACT:-}" ] && margs+=(--artifact "$AITBC_DEPLOY_MANIFEST_ARTIFACT")
    [ -n "${AITBC_DEPLOY_MANIFEST_TARGET:-}" ] && margs+=(--target "$AITBC_DEPLOY_MANIFEST_TARGET")
    [ -n "${AITBC_DEPLOY_MANIFEST_SIGNER:-}" ] && margs+=(--trusted-address "$AITBC_DEPLOY_MANIFEST_SIGNER")

    local vrc=0
    "$py" "$verifier" "$DEPLOY_MANIFEST_PATH" "${margs[@]}" || vrc=$?
    if [ "$vrc" -eq 0 ]; then
        success "deploy manifest verified for ${commit:0:12}"
        return 0
    fi
    if [ "$DEPLOY_MANIFEST_MODE" = "require" ]; then
        error "deploy manifest verification failed (rc=$vrc) — aborting update"
        return 1
    fi
    warning "deploy manifest verification failed (rc=$vrc) — continuing (warn mode)"
    return 0
}

# ----------------------------------------------------------------------------
# Step 1: git pull (with stash safety)
# ----------------------------------------------------------------------------
do_git_pull() {
    log "Step 1: Pulling latest code from $GIT_REMOTE (main)..."
    cd "$AITBC_ROOT" || { error "Cannot cd to $AITBC_ROOT"; return 1; }

    # Check for local changes
    if ! git diff --quiet || ! git diff --cached --quiet; then
        warning "Local changes detected — stashing before pull..."
        if ! git stash push -m "update.sh auto-stash $(date +%Y%m%d-%H%M%S)"; then
            error "Failed to stash local changes. Aborting pull."
            return 1
        fi
        local stashed=true
    fi

    local prev_head
    prev_head=$(git rev-parse HEAD)

    log "Step 1: Pulling latest code from $GIT_REMOTE (main)..."

    # Fetch first, then merge — works with URL directly (no remote ref needed)
    if ! git fetch "$GIT_REMOTE" main 2>/dev/null; then
        error "git fetch failed (network issue or bad remote: $GIT_REMOTE)"
        error "Check the URL or override with --gitea, --remote <url>, or AITBC_GIT_REMOTE env var"
        return 1
    fi

    local fetch_head merge_target
    fetch_head=$(git rev-parse FETCH_HEAD)

    if [ -n "$DEPLOY_TARGET_SHA" ]; then
        if ! merge_target=$(git rev-parse --verify "${DEPLOY_TARGET_SHA}^{commit}" 2>/dev/null); then
            error "AITBC_DEPLOY_SHA/--at is not a resolvable commit: $DEPLOY_TARGET_SHA"
            return 1
        fi
        if ! git merge-base --is-ancestor "$merge_target" FETCH_HEAD; then
            error "deploy pin $merge_target is not on fetched main ($fetch_head) — fetch again or fix the pin"
            return 1
        fi
        if [ "$merge_target" != "$fetch_head" ]; then
            log "Fleet rollout pin active: merging $merge_target (fetched main is $fetch_head)"
        fi
    else
        merge_target="$fetch_head"
    fi

    # #4094: verify incoming commit signatures before merging merge_target.
    # warn (default) annotates unsigned/untrusted heads; require fails closed.
    if ! aitbc_git_verify_range "$AITBC_ROOT" "$prev_head" "$merge_target" "product update"; then
        error "incoming commits failed signature verification (AITBC_UPDATE_SIGVERIFY=require)"
        if [ "${stashed:-}" = "true" ]; then
            warning "Your stashed changes are preserved: git stash list"
        fi
        return 1
    fi

    # aitbc#4711: signed deploy-manifest gate — the manifest must attest
    # this exact incoming commit before it is merged. warn annotates,
    # require aborts; no manifest configured = previous behaviour.
    if ! verify_deploy_manifest "$merge_target"; then
        if [ "${stashed:-}" = "true" ]; then
            warning "Your stashed changes are preserved: git stash list"
        fi
        return 1
    fi

    if ! git merge --ff-only "$merge_target"; then
        error "git merge --ff-only failed (non-fast-forward or local commits diverged)"
        error "Resolve manually: cd $AITBC_ROOT && git fetch $GIT_REMOTE main && git merge --ff-only $merge_target"
        if [ "${stashed:-}" = "true" ]; then
            warning "Your stashed changes are preserved: git stash list"
        fi
        return 1
    fi

    local new_head
    new_head=$(git rev-parse HEAD)

    if [ "$prev_head" = "$new_head" ]; then
        success "Already up to date (no changes pulled)"
        NO_CHANGES=true
    else
        success "Pulled new commits: $prev_head -> $new_head"
        git log --oneline "$prev_head".."$new_head" | head -20
        NO_CHANGES=false
    fi

    # Contracts' dependencies (forge-std, openzeppelin) are git submodules. Only
    # hosts that can actually build contracts need them fetched, so gate on the
    # foundry toolchain: a no-op where forge is absent or already initialized.
    if [ -f .gitmodules ] && command -v forge >/dev/null 2>&1; then
        if ! git submodule update --init --recursive; then
            warning "git submodule update failed — contract builds may miss lib/ deps"
        fi
    fi

    # Restore stashed changes
    if [ "${stashed:-}" = "true" ]; then
        warning "Attempting to restore stashed local changes..."
        if git stash pop; then
            success "Stashed changes restored"
        else
            # A conflicting pop leaves conflict markers in the working tree.
            # Restarting services into marker-laden code is worse than
            # stopping here, so this is fatal: reset the tree back to the
            # just-pulled HEAD (the stash is NOT dropped by a conflicting
            # pop — it stays in `git stash list`) and abort the update.
            error "Conflict restoring stash — aborting update before any restart"
            error "Resolve manually later: git stash pop  (stash preserved: git stash list)"
            git reset --hard HEAD
            return 1
        fi
    fi
}

# ----------------------------------------------------------------------------
# Step 2: Sync Python venv
# ----------------------------------------------------------------------------
sync_venv() {
    log "Step 2: Syncing Python virtual environment..."
    if [ ! -f "$VENV_DIR/bin/activate" ]; then
        error "venv broken (no activate script). Run setup.sh to recreate."
        return 1
    fi

    # shellcheck disable=SC1091
    if ! source "$VENV_DIR/bin/activate"; then
        error "Failed to activate venv"
        return 1
    fi

    # Post-activation assert: pip must resolve inside $VENV_DIR. A venv copied
    # out of the CI cache keeps bin/* shebangs pointing at
    # /var/cache/aitbc/python-venvs/... — a bare `pip` then runs a foreign
    # interpreter and every install lands in the cache venv. A stale
    # VIRTUAL_ENV in bin/activate similarly prepends the cache bin dir to
    # PATH. Fail loudly here instead of silently drifting the node.
    local pip_resolved pip_location pip_shebang
    pip_resolved="$(command -v pip 2>/dev/null || true)"
    pip_location="$("$VENV_DIR/bin/python" -m pip -V 2>/dev/null || true)"
    pip_shebang="$(head -n1 "$VENV_DIR/bin/pip" 2>/dev/null || true)"
    if [ "$pip_resolved" != "$VENV_DIR/bin/pip" ] \
       || [[ "$pip_location" != *"$VENV_DIR/"* ]] \
       || [[ "$pip_shebang" != '#!'*"$VENV_DIR/bin/"* ]]; then
        error "venv sanity check failed — pip does not resolve inside $VENV_DIR:"
        error "  command -v pip         = ${pip_resolved:-<not found>}  (expected $VENV_DIR/bin/pip)"
        error "  python -m pip -V       = ${pip_location:-<no output>}"
        error "  head -1 bin/pip        = ${pip_shebang:-<unreadable>}  (expected #!$VENV_DIR/bin/python*)"
        error "bin/* shebangs or activate likely point at a stale cache venv — recreate it with setup.sh"
        return 1
    fi

    # Upgrade pip via the venv interpreter itself — never a bare `pip`, which
    # could resolve to a script with a foreign shebang. stderr stays visible:
    # discarding it is what let wrong-venv installs fail silently.
    "$VENV_DIR/bin/python" -m pip install --upgrade pip --quiet || warning "pip upgrade failed (continuing)"

    # Try install-profiles.sh with detected profile (mirrors setup.sh)
    local role profile
    role=$(get_node_role)
    profile=$(get_profile "$role")
    log "Detected install profile: $profile"

    if [ -x "$INSTALL_PROFILES_SCRIPT" ]; then
        log "Running install-profiles.sh $profile..."
        if ! "$INSTALL_PROFILES_SCRIPT" "$profile" >/dev/null 2>&1; then
            warning "install-profiles.sh failed for profile '$profile' — falling back to requirements.txt"
            fallback_pip_install
        else
            success "Profile dependencies installed"
        fi
    else
        warning "install-profiles.sh not found — using requirements.txt fallback"
        fallback_pip_install
    fi

    # Always reinstall CLI (it's editable, but -e ensures entry points refresh)
    if [ -f "$AITBC_ROOT/cli/setup.py" ] || [ -f "$AITBC_ROOT/cli/pyproject.toml" ]; then
        log "Reinstalling AITBC CLI..."
        # shellcheck disable=SC2015
        ( cd "$AITBC_ROOT/cli" && "$VENV_DIR/bin/python" -m pip install -e . --quiet ) \
            && success "CLI reinstalled" \
            || warning "CLI reinstall failed (continuing)"
    fi

    # Refresh repo-local path packages (aitbc-shared, packages/py/*) so imports
    # like aitbc_errors resolve even when install-profiles.sh falls back to
    # requirements.txt. install-path-packages.sh installs them in one pip
    # invocation (order-independent) and fails loudly -- the previous per-package
    # loop here hid failures behind --quiet 2>/dev/null and only worked because
    # dependencies happened to sort first alphabetically. A failure is an error,
    # not a warning: a venv missing these packages breaks on first import.
    # AITBC_EXTRA_VENVS is honoured inside install-path-packages.sh.
    log "Installing repo-local packages..."
    if ! "$AITBC_ROOT/scripts/utils/install-path-packages.sh" "$VENV_DIR"; then
        error "Failed to install repo-local path packages"
        return 1
    fi

    # #5330: pip install only ever adds — a package dropped from the
    # requirements otherwise stays installed forever (orjson did, fleet-wide,
    # after #5325). The hygiene pass uninstalls the deliberate-removal ledger
    # and reports unpinned drift. Never fatal to the deploy: a removal
    # failure surfaces in the deploy log and the drift report.
    if [ -x "$AITBC_ROOT/scripts/deployment/venv-package-hygiene.sh" ]; then
        profile_req="$AITBC_ROOT/.requirements/requirements-$profile.txt.filtered"
        [ -f "$profile_req" ] || profile_req="$AITBC_ROOT/.requirements/requirements-$profile.txt"
        hygiene_reqs=""
        [ -f "$profile_req" ] && hygiene_reqs="$profile_req"
        [ -f "$AITBC_ROOT/requirements.txt" ] && hygiene_reqs="$hygiene_reqs $AITBC_ROOT/requirements.txt"
        [ -f "$AITBC_ROOT/requirements-dev.txt" ] && hygiene_reqs="$hygiene_reqs $AITBC_ROOT/requirements-dev.txt"
        if ! HYGIENE_REQUIREMENTS="$hygiene_reqs" HYGIENE_VENV_DIR="$VENV_DIR" AITBC_ROOT="$AITBC_ROOT" \
             "$AITBC_ROOT/scripts/deployment/venv-package-hygiene.sh"; then
            warning "venv package hygiene reported problems (see above — continuing)"
        fi
    fi
}

fallback_pip_install() {
    log "Installing from requirements.txt..."
    if [ -f "$AITBC_ROOT/requirements.txt" ]; then
        # shellcheck disable=SC2015
        "$VENV_DIR/bin/python" -m pip install -r "$AITBC_ROOT/requirements.txt" --quiet \
            && success "Core requirements installed" \
            || warning "Failed to install some core requirements"
    fi
    if [ -f "$AITBC_ROOT/cli/requirements-cli.txt" ]; then
        "$VENV_DIR/bin/python" -m pip install -r "$AITBC_ROOT/cli/requirements-cli.txt" --quiet \
            || warning "Failed to install some CLI requirements"
    fi
}

# ----------------------------------------------------------------------------
# Step 2b: Code-tree ownership (#3686)
# ----------------------------------------------------------------------------
# Units run ProtectSystem=strict with no /opt/aitbc write path, so the
# checkout must not be writable by the service user — on node2 the tree
# was owned by `aitbc`, letting a compromised service rewrite every
# unit's code. update.sh runs as root; enforcing root:root here keeps the
# tree non-service-writable across pulls (git-created files are already
# root-owned). Non-fatal: strict already denies the write at the unit
# level; this is defense-in-depth for anything running outside systemd.
harden_code_tree_ownership() {
    log "Step 2b: Ensuring code tree is root-owned..."
    if [ ! -d "$AITBC_ROOT" ]; then
        warning "AITBC_ROOT $AITBC_ROOT missing — skipping ownership hardening"
        return 0
    fi
    if chown -R root:root "$AITBC_ROOT" 2>/dev/null; then
        success "Code tree root-owned ($AITBC_ROOT)"
    else
        warning "chown -R root:root $AITBC_ROOT failed — services still cannot write it under ProtectSystem=strict"
    fi
}

# ----------------------------------------------------------------------------
# Step 3: Relink systemd unit files
# ----------------------------------------------------------------------------
relink_systemd() {
    log "Step 3: Relinking systemd unit files..."
    if [ ! -x "$LINK_SYSTEMD_SCRIPT" ]; then
        error "link-systemd.sh not found or not executable: $LINK_SYSTEMD_SCRIPT"
        return 1
    fi

    # Snapshot the aitbc-* units present before the relink. The sweep used to
    # delete every aitbc-* entry and only re-link role-allowed units — the
    # 2026-10-04 deploy lost the monitoring timers fleet-wide while the run
    # reported success. Comparing before/after makes a silent drop loud.
    local before_set
    before_set=$(
        for u in "$ACTIVE_SYSTEMD_DIR"/aitbc-*; do
            [ -e "$u" ] || [ -L "$u" ] || continue
            basename "$u"
        done | sort -u
    )

    "$LINK_SYSTEMD_SCRIPT" 2>&1 | sed 's/^/    /'
    link_exit=${PIPESTATUS[0]}
    if [[ $link_exit -eq 0 ]]; then
        success "Systemd unit files relinked (role-aware)"
    else
        warning "link-systemd.sh reported errors (exit $link_exit) — check output above"
    fi

    local after_set
    after_set=$(
        for u in "$ACTIVE_SYSTEMD_DIR"/aitbc-*; do
            [ -e "$u" ] || [ -L "$u" ] || continue
            basename "$u"
        done | sort -u
    )

    # Units that were linked before and are gone now. DISABLED_SERVICES is a
    # deliberate demotion — its names may legitimately vanish.
    if [[ -z "${DISABLED_SERVICES+x}" && -f "$NODE_ENV_FILE" ]]; then
        DISABLED_SERVICES=$(grep -E '^DISABLED_SERVICES=' "$NODE_ENV_FILE" | tail -1 | cut -d= -f2- | tr -d '"')
    fi
    local vanished=() name base
    while IFS= read -r name; do
        [ -n "$name" ] || continue
        printf '%s\n' "$after_set" | grep -qxF "$name" && continue
        base="${name%.service.d}"; base="${base%.timer.d}"
        base="${base%.service}";  base="${base%.timer}"
        local d skip=false
        for d in ${DISABLED_SERVICES:-}; do
            [ "$base" = "$d" ] && { skip=true; break; }
        done
        [ "$skip" = true ] || vanished+=("$name")
    done <<< "$before_set"

    if [ "${#vanished[@]}" -gt 0 ]; then
        error "Relink dropped aitbc-* unit file(s) that were present before:"
        for name in "${vanished[@]}"; do
            error "  vanished: $name"
        done
        error "Restore them (systemctl link …) or add their basenames to DISABLED_SERVICES in $NODE_ENV_FILE"
        return 1
    fi

    log "Running systemctl daemon-reload..."
    # shellcheck disable=SC2015
    systemctl daemon-reload && success "daemon-reload complete" \
        || warning "daemon-reload failed"
}

# ----------------------------------------------------------------------------
# Step 4: Enable services for this role
# ----------------------------------------------------------------------------
enable_services() {
    log "Step 4: Ensuring services are enabled for this role..."
    local role
    role=$(get_node_role)
    log "Node role: $role"

    # Per-node demotion list (mirrors link-systemd.sh): a unit basename in
    # DISABLED_SERVICES is never enabled here, and if it is somehow enabled
    # already it is disabled now — a demoted host keeps its retired units off.
    if [[ -z "${DISABLED_SERVICES+x}" && -f "$NODE_ENV_FILE" ]]; then
        DISABLED_SERVICES=$(grep -E '^DISABLED_SERVICES=' "$NODE_ENV_FILE" | tail -1 | cut -d= -f2- | tr -d '"')
    fi

    # Get list of currently-installed aitbc unit files (after relink)
    local svc name base
    for svc in "$ACTIVE_SYSTEMD_DIR"/aitbc-*.service; do
        [ -f "$svc" ] || continue
        name=$(basename "$svc")
        base="${name%.service}"
        local disabled_unit=false d
        for d in ${DISABLED_SERVICES:-}; do
            if [ "$base" = "$d" ]; then disabled_unit=true; break; fi
        done
        if [ "$disabled_unit" = "true" ]; then
            if systemctl is-enabled "$name" >/dev/null 2>&1; then
                if systemctl disable "$name" >/dev/null 2>&1; then
                    log "  disabled (DISABLED_SERVICES): $name"
                else
                    warning "  could not disable $name (DISABLED_SERVICES)"
                fi
            else
                log "  skipping (DISABLED_SERVICES): $name"
            fi
            continue
        fi
        if systemctl enable "$name" 2>/dev/null | grep -q "Created symlink\|already enabled" ; then
            : # quiet on success
        fi
    done
    # Enable timers too
    local timer
    for timer in "$ACTIVE_SYSTEMD_DIR"/aitbc-*.timer; do
        [ -f "$timer" ] || continue
        name=$(basename "$timer")
        base="${name%.timer}"
        local disabled_timer=false d2
        for d2 in ${DISABLED_SERVICES:-}; do
            if [ "$base" = "$d2" ]; then disabled_timer=true; break; fi
        done
        if [ "$disabled_timer" = "true" ]; then
            if systemctl is-enabled "$name" >/dev/null 2>&1; then
                systemctl disable "$name" >/dev/null 2>&1 \
                    && log "  disabled (DISABLED_SERVICES): $name" \
                    || warning "  could not disable $name (DISABLED_SERVICES)"
            else
                log "  skipping (DISABLED_SERVICES): $name"
            fi
            continue
        fi
        systemctl enable "$name" 2>/dev/null || true
    done
    success "Service enablement reviewed"
}

# ----------------------------------------------------------------------------
# Step 4a: Ensure shared and per-service env files exist
# ----------------------------------------------------------------------------
ensure_env_files() {
    log "Step 4a: Ensuring AITBC environment files exist..."
    mkdir -p "$AITBC_ETC_DIR"

    # Env files may carry secrets (PROPOSER_KEY, API keys, DB passwords), so
    # they are created owner-only (0600), never 0644. The owner follows the
    # unit's User= so a service that reads its env file directly — rather
    # than via systemd EnvironmentFile=, which systemd parses as root —
    # keeps read access; anything unresolvable falls back to root.
    local unit base env_file svc_user
    for unit in "$ACTIVE_SYSTEMD_DIR"/aitbc-*.service "$ACTIVE_SYSTEMD_DIR"/aitbc-*.timer; do
        [ -e "$unit" ] || continue
        base=$(basename "$unit")
        base="${base%.service}"
        base="${base%.timer}"
        env_file="$AITBC_ETC_DIR/${base}.env"
        if [ ! -f "$env_file" ]; then
            svc_user=$(sed -n 's/^User=//p' "$unit" | head -1 | tr -d '"')
            case "$svc_user" in
                "" | *[!a-zA-Z0-9_-]*) svc_user=root ;;
            esac
            if ! id "$svc_user" >/dev/null 2>&1; then
                svc_user=root
            fi
            if install -o "$svc_user" -m 0600 /dev/null "$env_file" 2>/dev/null; then
                log "Created missing per-service env file: $env_file ($svc_user 0600)"
            else
                # Non-root context (tests): owner stays the caller, still 0600.
                touch "$env_file"
                chmod 600 "$env_file"
                log "Created missing per-service env file: $env_file (0600)"
            fi
        else
            # Pre-existing env files: drop other-class access. World-readable
            # secret-bearing env files are the #1719 finding; owner/group
            # perms are preserved so legitimate readers are unaffected.
            chmod o-rwx "$env_file" 2>/dev/null || true
        fi
    done

    for common in "$NODE_ENV_FILE" "$BLOCKCHAIN_ENV_FILE"; do
        if [ ! -f "$common" ]; then
            if id aitbc >/dev/null 2>&1; then
                install -o aitbc -m 0600 /dev/null "$common" 2>/dev/null \
                    || { touch "$common"; chmod 600 "$common"; }
            else
                install -o root -m 0600 /dev/null "$common" 2>/dev/null \
                    || { touch "$common"; chmod 600 "$common"; }
            fi
            log "Created missing shared env file: $common (0600)"
        else
            chmod o-rwx "$common" 2>/dev/null || true
        fi
    done

    # #3190: the unit loop above only covers env files of ACTIVE/linked
    # units — env files written for units this node does not run
    # (coordinator-api/exchange/wallet/p2p on follower/customer roles)
    # escaped it and stayed world-readable with DB passwords/JWT_SECRET.
    # Sweep EVERY $AITBC_ETC_DIR/*.env so no env file keeps other-class
    # access. bootstrap.env is the documented exception: the PUBLIC
    # follower bootstrap served at /agent/bootstrap.env must stay
    # world-readable.
    local env_f
    for env_f in "$AITBC_ETC_DIR"/*.env; do
        [ -e "$env_f" ] || continue
        [ "$(basename "$env_f")" = "bootstrap.env" ] && continue
        chmod o-rwx "$env_f" 2>/dev/null || true
    done

    # #5283: dropping other-class access is only safe while owner or group
    # keeps the service user in — on a root-owned file the others bit was
    # the ONLY access the aitbc user had, systemd parses EnvironmentFile=
    # as root either way, and the services that open the file themselves
    # died on PermissionError while the update reported success. Walk
    # every unit's EnvironmentFile= list and verify its User= can still
    # read each file; a file it cannot read is re-owned to that user at
    # 0600 — the shape a missing file is created with. Distinct users
    # loading one file: the first unreadable reader wins the ownership,
    # and the loop re-verifies the rest against group/other bits, so a
    # shared file owned by one of them stays readable to the others only
    # if it was before — the fleet runs a single service user, so this
    # collapse is the designed case, not a compromise.
    ensure_env_readability
    success "Environment files verified"
}

# True when `user` can read `file` — tested through the real permission
# system when we can (runuser as root), else by owner/group/other bits.
_env_user_can_read() {
    local file="$1" user="$2"
    [ "$user" = "root" ] && return 0
    if [ "$(id -u 2>/dev/null)" = "0" ] && id "$user" >/dev/null 2>&1; then
        runuser -u "$user" -- test -r "$file" 2>/dev/null && return 0
        su -s /bin/sh -c "test -r '$file'" "$user" 2>/dev/null && return 0
        return 1
    fi
    # Non-root (tests): decide from the mode bits. The owner test is exact;
    # the group test checks the user's real group membership.
    local owner group mode
    owner=$(stat -c %U "$file" 2>/dev/null) || return 1
    group=$(stat -c %G "$file" 2>/dev/null) || return 1
    mode=$(stat -c %a "$file" 2>/dev/null) || return 1
    [ "$owner" = "$user" ] && [ $((8#$mode & 400)) -ne 0 ] && return 0
    if id -G -n "$user" 2>/dev/null | tr ' ' '\n' | grep -qx "$group" && [ $((8#$mode & 040)) -ne 0 ]; then
        return 0
    fi
    [ $((8#$mode & 004)) -ne 0 ] && return 0
    return 1
}

ensure_env_readability() {
    local unit base svc_user envref env_file repaired=0
    for unit in "$ACTIVE_SYSTEMD_DIR"/aitbc-*.service; do
        [ -e "$unit" ] || continue
        base=$(basename "$unit" .service)
        svc_user=$(sed -n 's/^User=//p' "$unit" | head -1 | tr -d '"')
        case "$svc_user" in
            "" | *[!a-zA-Z0-9_-]*) svc_user=root ;;
        esac
        [ "$svc_user" = "root" ] && continue
        while IFS= read -r envref; do
            envref="${envref#-}"
            envref="${envref//%N/$base}"
            case "$envref" in
                "$AITBC_ETC_DIR"/*.env) ;;
                *) continue ;;
            esac
            env_file="$envref"
            [ -e "$env_file" ] || continue
            [ "$(basename "$env_file")" = "bootstrap.env" ] && continue
            if ! _env_user_can_read "$env_file" "$svc_user"; then
                if chown "$svc_user" "$env_file" 2>/dev/null; then
                    chmod 600 "$env_file"
                    warning "env file $env_file was unreadable for $svc_user — re-owned ($svc_user 0600) (#5283)"
                    repaired=$((repaired + 1))
                else
                    # Non-root context: cannot re-own. Make the failure
                    # loud rather than silent — the service will not start.
                    warning "env file $env_file is unreadable for $svc_user and cannot be re-owned here"
                fi
            fi
        done < <(sed -n 's/^EnvironmentFile=//p' "$unit" | tr -d '"' | tr ' ' '\n')
    done
    [ "$repaired" -gt 0 ] && log "env readability repaired on $repaired file(s)"
    return 0
}

# ----------------------------------------------------------------------------
# Step 4b: Update /usr/local/bin/aitbc wrapper if it is stale
# ----------------------------------------------------------------------------
ensure_aitbc_wrapper() {
    log "Step 4b: Ensuring aitbc CLI wrapper is up to date..."
    local wrapper="/usr/local/bin/aitbc"
    local expected='#!/bin/sh
set -e
. /opt/aitbc/venv/bin/activate
exec /opt/aitbc/venv/bin/python -m aitbc_cli.core.main "$@"'

    if [ -f "$wrapper" ] && diff -q <(printf '%s\n' "$expected") "$wrapper" >/dev/null 2>&1; then
        log "aitbc wrapper already up to date"
        return 0
    fi

    printf '%s\n' "$expected" > "$wrapper"
    chmod +x "$wrapper"
    success "Updated aitbc wrapper at $wrapper"
}

# ----------------------------------------------------------------------------
# Step 4x: Repair monitor log ownership
# ----------------------------------------------------------------------------
# Flat logs under root-owned /var/log/aitbc are appended by User=aitbc oneshot
# monitors. A manual root run of a monitor script leaves a root-owned log the
# service can no longer append (seen 2026-09: memory-monitor "Permission
# denied" on every timer run fleet-wide for ~2 weeks). Reassert on every update.
ensure_monitor_log_files() {
    local logf
    # The monitor scripts moved to the aitbc-ops companion checkout (#3211),
    # and their LOG_FILE uses the ${VAR:-/var/log/...} form — matching only
    # LOG_FILE="/var/log/..." found nothing, so the ownership fix never ran.
    # Take every /var/log/aitbc path literal instead: LOG_FILE defaults,
    # --alert-log args and .service ExecStart lines all carry the same shape.
    local -a sources=()
    if [ -d "$AITBC_OPS_ROOT/scripts/monitoring" ]; then
        sources+=("$AITBC_OPS_ROOT"/scripts/monitoring/*.sh
                  "$AITBC_OPS_ROOT"/scripts/monitoring/*.py
                  "$AITBC_OPS_ROOT"/scripts/monitoring/*.service)
    fi
    [ -d "$AITBC_ROOT/scripts/monitoring" ] && sources+=("$AITBC_ROOT"/scripts/monitoring/*.sh)
    if [ "${#sources[@]}" -gt 0 ]; then
        while IFS= read -r logf; do
            [ -n "$logf" ] || continue
            if [ -f "$logf" ]; then
                chown aitbc:adm "$logf" 2>/dev/null || true
                chmod 0640 "$logf" 2>/dev/null || true
            else
                install -o aitbc -g adm -m 0640 /dev/null "$logf" 2>/dev/null || true
            fi
        done < <(grep -rhoE '/var/log/aitbc/[A-Za-z0-9._-]+\.(log|jsonl|txt)' \
            "${sources[@]}" 2>/dev/null | sort -u)
    fi
    log "Monitor log files verified (aitbc-owned)"
}

# ----------------------------------------------------------------------------
# Step 4y: Install the canonical logrotate stanza
# ----------------------------------------------------------------------------
# Reasserted on every update so a missing or stale /etc/logrotate.d/aitbc is
# repaired without operator action (flat monitor logs grow unbounded otherwise).
ensure_logrotate_config() {
    local src="$AITBC_ROOT/scripts/deployment/aitbc-logrotate.conf"
    if ! command -v logrotate >/dev/null 2>&1; then
        log "logrotate not installed — skipping /etc/logrotate.d/aitbc"
        return 0
    fi
    if [ -f "$src" ]; then
        install -o root -g root -m 0644 "$src" /etc/logrotate.d/aitbc
        log "logrotate config installed at /etc/logrotate.d/aitbc"
    fi
}

# ----------------------------------------------------------------------------
# Step 4e: Scope consensus-signing keys to the blockchain services
# ----------------------------------------------------------------------------
# VALIDATOR_KEYS / PROPOSER_KEY must not live in the shared
# blockchain-secrets.env (loaded by every aitbc service). Move them to the
# root-only validator-secrets.env, which only the blockchain units read.
ensure_validator_secrets_scope() {
    log "Step 4e: Checking consensus-signing secret scope..."
    local secrets_env="${AITBC_SECRETS_ENV:-/etc/aitbc/blockchain-secrets.env}"
    local validator_env="${AITBC_VALIDATOR_SECRETS_ENV:-/etc/aitbc/validator-secrets.env}"
    local var src moved=0

    for var in PROPOSER_KEY VALIDATOR_KEYS; do
        for src in "$secrets_env" "$BLOCKCHAIN_ENV_FILE" "$NODE_ENV_FILE"; do
            [ -f "$src" ] || continue
            local src_val="" get_rc=0 existing=""
            src_val=$("$SYSTEMD_ENV_SCRIPT" get "$src" "$var" 2>/dev/null) || get_rc=$?
            [ "$get_rc" -ne 0 ] && continue
            # umask scoped to a subshell — it used to leak out of this function
            # and silently change permissions for every later step's writes.
            ( umask 077; touch "$validator_env" )
            existing=$("$SYSTEMD_ENV_SCRIPT" get "$validator_env" "$var" 2>/dev/null || true)
            if [ -z "$existing" ]; then
                ( umask 077; "$SYSTEMD_ENV_SCRIPT" append "$validator_env" "${var}=${src_val}" )
                log "Moved $var from $src -> $validator_env"
                moved=1
                # systemd-env remove, not sed -i: the remove writes through the
                # existing inode, so the aitbc-owned env file keeps its owner
                # and mode — sed -i's temp+rename replaced it with root-owned
                # metadata and the services could no longer read it (#5291).
                "$SYSTEMD_ENV_SCRIPT" remove "$src" "$var"
            elif [ "$existing" = "$src_val" ]; then
                log "Dropped duplicate $var from $src (identical to $validator_env)"
                "$SYSTEMD_ENV_SCRIPT" remove "$src" "$var"
            else
                # A DIFFERENT key value is never deleted: dropping the only
                # copy of live key material is worse than leaving a duplicate.
                warning "$var in $src DIFFERS from the value already in $validator_env"
                warning "keeping both copies — resolve the mismatch manually ($validator_env wins at runtime)"
            fi
        done
    done

    if [ -f "$validator_env" ]; then
        chown root:root "$validator_env"
        chmod 600 "$validator_env"
    fi
    if [ "$moved" -eq 0 ]; then
        log "Signing secrets already scoped (or absent) — nothing to move"
    else
        success "Consensus-signing secrets scoped to $validator_env"
    fi
}

# ----------------------------------------------------------------------------
# Step 4f: Re-render website branding after a pull
# ----------------------------------------------------------------------------
# The static site is served straight from the checkout; pulls can revert
# rendered domain/chain-id tokens. The renderer is fleet-operations tooling
# after the repo split: when the companion ops checkout exists it rewrites the
# tokens from website.env; without it a public node skips the optional render
# cleanly instead of depending on scripts/ops paths that are carved out.
# Opt-in: no website.env -> nothing to do.
render_website_files() {
    local website_env="${WEBSITE_ENV_FILE:-$AITBC_ETC_DIR/website.env}"
    [ -f "$website_env" ] || return 0
    local script="$AITBC_OPS_ROOT/scripts/ops/render-website.sh"
    if [ ! -f "$script" ]; then
        warning "website.env present but $script is missing — skipping optional website render (install aitbc-ops for fleet branding)"
        return 0
    fi
    if AITBC_ROOT="$AITBC_ROOT" WEBSITE_ENV_FILE="$website_env" NODE_ENV_FILE="$NODE_ENV_FILE" BRIDGE_ENV_FILE="$AITBC_ETC_DIR/aitbc-bridge-monitor.env" STATE_FILE="$AITBC_ETC_DIR/.website-rendered.env" bash "$script"; then
        success "Website branding rendered"
    else
        warning "render-website.sh failed — site may show stale branding"
    fi
}

# ----------------------------------------------------------------------------
# Step 4c: Ensure consensus-safety env defaults
# ----------------------------------------------------------------------------
ensure_consensus_env_defaults() {
    if [ ! -f "$BLOCKCHAIN_ENV_FILE" ]; then
        return
    fi
    if ! grep -q "^BLOCK_SCOPED_PREREGISTERED_TRANSACTIONS=" "$BLOCKCHAIN_ENV_FILE"; then
        "$SYSTEMD_ENV_SCRIPT" append "$BLOCKCHAIN_ENV_FILE" "BLOCK_SCOPED_PREREGISTERED_TRANSACTIONS=true"
        log "Added BLOCK_SCOPED_PREREGISTERED_TRANSACTIONS=true to $BLOCKCHAIN_ENV_FILE"
    fi
    if ! grep -q "^SYNC_STATE_ROOT_VALIDATION_ENABLED=" "$BLOCKCHAIN_ENV_FILE"; then
        "$SYSTEMD_ENV_SCRIPT" append "$BLOCKCHAIN_ENV_FILE" "SYNC_STATE_ROOT_VALIDATION_ENABLED=true"
        log "Added SYNC_STATE_ROOT_VALIDATION_ENABLED=true to $BLOCKCHAIN_ENV_FILE"
    fi
}

# ----------------------------------------------------------------------------
# Step 4d: Ensure gossip/subscription transport defaults
# ----------------------------------------------------------------------------
ensure_gossip_defaults() {
    if [ ! -f "$BLOCKCHAIN_ENV_FILE" ]; then
        return
    fi

    if ! grep -q "^subscription_enabled=" "$BLOCKCHAIN_ENV_FILE"; then
        "$SYSTEMD_ENV_SCRIPT" append "$BLOCKCHAIN_ENV_FILE" "subscription_enabled=true"
        log "Added subscription_enabled=true to $BLOCKCHAIN_ENV_FILE"
    fi
    if ! grep -q "^subscription_transport=" "$BLOCKCHAIN_ENV_FILE"; then
        "$SYSTEMD_ENV_SCRIPT" append "$BLOCKCHAIN_ENV_FILE" "subscription_transport=websocket"
        log "Added subscription_transport=websocket to $BLOCKCHAIN_ENV_FILE"
    fi

    local blockchain_mode=""
    if [ -f "$BLOCKCHAIN_ENV_FILE" ]; then
        blockchain_mode=$(grep "^BLOCKCHAIN_MODE=" "$BLOCKCHAIN_ENV_FILE" | cut -d= -f2 | tr -d '[:space:]')
    fi
    blockchain_mode="${blockchain_mode:-follower}"

    if [ "$blockchain_mode" = "hub" ]; then
        if ! grep -q "^GOSSIP_BACKEND=" "$BLOCKCHAIN_ENV_FILE"; then
            "$SYSTEMD_ENV_SCRIPT" append "$BLOCKCHAIN_ENV_FILE" "GOSSIP_BACKEND=redis"
            log "Added gossip_backend=redis to $BLOCKCHAIN_ENV_FILE"
        fi
        if ! grep -q "^GOSSIP_BROADCAST_URL=" "$BLOCKCHAIN_ENV_FILE"; then
            "$SYSTEMD_ENV_SCRIPT" append "$BLOCKCHAIN_ENV_FILE" "GOSSIP_BROADCAST_URL=redis://localhost:6379"
            log "Added gossip_broadcast_url to $BLOCKCHAIN_ENV_FILE"
        fi
    else
        if ! grep -q "^GOSSIP_BACKEND=" "$BLOCKCHAIN_ENV_FILE"; then
            "$SYSTEMD_ENV_SCRIPT" append "$BLOCKCHAIN_ENV_FILE" "GOSSIP_BACKEND=websocket"
            log "Added gossip_backend=websocket to $BLOCKCHAIN_ENV_FILE"
        fi
        if ! grep -q "^GOSSIP_WEBSOCKET_URL=" "$BLOCKCHAIN_ENV_FILE"; then
            # Derive from default_peer_rpc_url if present. When there is no
            # usable hub URL there is no safe default — writing a placeholder
            # host here leaves the node silently misconfigured.
            local hub_url
            hub_url=$(grep "^DEFAULT_PEER_RPC_URL=" "$BLOCKCHAIN_ENV_FILE" | cut -d= -f2- | tr -d '[:space:]')
            if [ -n "$hub_url" ] && [ "$hub_url" != "http://127.0.0.1:8202" ]; then
                hub_url="$(printf '%s' "$hub_url" | sed 's|^https://|wss://|; s|^http://|ws://|')/rpc/gossip/ws"
                "$SYSTEMD_ENV_SCRIPT" append "$BLOCKCHAIN_ENV_FILE" "GOSSIP_WEBSOCKET_URL=$hub_url"
                log "Added gossip_websocket_url to $BLOCKCHAIN_ENV_FILE"
            else
                warning "GOSSIP_WEBSOCKET_URL left unset — set it (or DEFAULT_PEER_RPC_URL) in $BLOCKCHAIN_ENV_FILE to the hub's URL"
            fi
        fi
    fi
}

# ----------------------------------------------------------------------------
# Step 4g: Sync Prometheus rule files where Prometheus actually runs
#
# /etc/prometheus/*.yml are copies of the ops repo's scripts/monitoring/*.yml,
# not symlinks: deploy-rules.sh validates the source file with promtool BEFORE
# anything is deployed, so malformed rules can never leave Prometheus failing
# to start after a routine restart. Only hosts serving Prometheus reach this
# step — update.sh runs fleet-wide. The rule bundle is OPS after the repo
# split; a product-only node skips it cleanly, while a fleet node with the
# companion checkout at AITBC_OPS_ROOT keeps the full behavior.
# ----------------------------------------------------------------------------
deploy_prometheus_rules() {
    # systemctl cat, not list-unit-files | grep -q: under this script's
    # pipefail, grep -q's early exit SIGPIPEs the producer and the gate
    # intermittently reports "no prometheus" on the host that runs it.
    if ! systemctl cat prometheus.service >/dev/null 2>&1; then
        return 0
    fi
    local deploy_script="$AITBC_OPS_ROOT/scripts/monitoring/deploy-rules.sh"
    if [ ! -x "$deploy_script" ]; then
        warning "deploy-rules.sh not executable: $deploy_script — skipping optional Prometheus rules sync (install aitbc-ops for fleet monitoring)"
        return 0
    fi
    log "Step 4g: Syncing Prometheus rule files..."
    if "$deploy_script"; then
        success "Prometheus rules synced"
    else
        # A failed deploy leaves the previously-deployed rules live and must
        # not abort the rest of the update.
        warning "deploy-rules.sh failed — deployed rules left unchanged"
    fi
}

# ----------------------------------------------------------------------------
# Step 5: Run Alembic DB migrations for all services with alembic.ini
#
# The logic lives in run-migrations.sh so that deploy.sh, which installs a node from
# scratch, runs the same thing. It used to live here alone, which is why a first install
# started every service without ever migrating (V23-79). Exec'd rather than sourced: it
# sets `set -euo pipefail`, which this script refuses on purpose (see line 40).
# ----------------------------------------------------------------------------
run_migrations() {
    log "Step 5: Running Alembic DB migrations and verifying schemas..."
    AITBC_ROOT="$AITBC_ROOT" VENV_DIR="$VENV_DIR" "$RUN_MIGRATIONS_SCRIPT"
}

# ----------------------------------------------------------------------------
# Step 6: Restart all aitbc services
# ----------------------------------------------------------------------------
restart_services() {
    log "Step 6: Restarting all aitbc services..."
    local services=()
    local svc

    # Gather currently-active aitbc services
    while read -r svc; do
        [ -n "$svc" ] && services+=("$svc")
    done < <(systemctl list-units --type=service --state=running --no-legend --no-pager 2>/dev/null | awk '$1 ~ /^aitbc-/{print $1}')

    if [ "${#services[@]}" -eq 0 ]; then
        warning "No aitbc services currently running — nothing to restart"
        return 0
    fi

    log "Restarting ${#services[@]} services: ${services[*]}"
    RESTARTED_SERVICES=("${services[@]}")
    local failed=()
    for svc in "${services[@]}"; do
        if systemctl restart "$svc" 2>/dev/null; then
            log "  restarted: $svc"
        else
            warning "  failed to restart: $svc"
            failed+=("$svc")
        fi
    done

    # Give services a moment to come up
    log "Waiting 10s for services to settle..."
    sleep 10

    local active_count=0
    for svc in "${services[@]}"; do
        # This loop measures how many services came back; an inactive one is the
        # expected case it is counting, not an error, so do not let errexit see it.
        if systemctl is-active --quiet "$svc" 2>/dev/null; then
            active_count=$((active_count + 1))
        fi
    done
    log "Services active after restart: ${active_count}/${#services[@]}"

    if [ "${#failed[@]}" -gt 0 ]; then
        warning "Failed to restart: ${failed[*]}"
        warning "Inspect logs: journalctl -u <service> -n 50 --no-pager"
    fi
}

# ----------------------------------------------------------------------------
# Step 6: Health check
# ----------------------------------------------------------------------------
run_health_check() {
    log "Step 7: Running health check..."
    if [ ! -x "$HEALTH_CHECK_SCRIPT" ]; then
        warning "Health check script not found or not executable: $HEALTH_CHECK_SCRIPT"
        return 0
    fi
    # timeout bounds the whole run: every probe has --max-time, but a wedged
    # systemctl/ps call must not hang the deploy either (#3198).
    if timeout 600 "$HEALTH_CHECK_SCRIPT"; then
        success "Health check passed"
    else
        warning "Health check reported issues — see output above"
    fi

    verify_proposer
}

# #5283: a unit in a restart loop can read active in the moments between
# deaths — node0's block services died every few seconds for minutes while
# the update that caused it logged exit=0. Verify twice, seconds apart:
# any unit that was active before the update and is not active at BOTH
# looks fails the update's exit code.
verify_services_stayed_up() {
    [ "${#RESTARTED_SERVICES[@]}" -eq 0 ] && return 0
    local svc down_first=() down_final=()
    for svc in "${RESTARTED_SERVICES[@]}"; do
        if ! systemctl is-active --quiet "$svc" 2>/dev/null; then
            down_first+=("$svc")
        fi
    done
    [ "${#down_first[@]}" -eq 0 ] && return 0
    sleep "${STAYED_UP_RECHECK_SECONDS:-5}"
    for svc in "${down_first[@]}"; do
        if ! systemctl is-active --quiet "$svc" 2>/dev/null; then
            down_final+=("$svc")
        fi
    done
    if [ "${#down_final[@]}" -gt 0 ]; then
        warning "Services down after update (active before it): ${down_final[*]}"
        warning "The update is a failure even though earlier steps passed — inspect: journalctl -u <service> -n 50"
        return 1
    fi
    return 0
}

verify_proposer() {
    # Parsed, not sourced — same systemd EnvironmentFile semantics as
    # get_node_role (see _env_val above).
    local blockchain_mode
    blockchain_mode=$(_env_val BLOCKCHAIN_MODE blockchain_mode)

    if [ "$blockchain_mode" = "hub" ]; then
        log "Verifying hub proposer..."
        local local_health
        local_health=$(curl -sf --max-time 10 http://127.0.0.1:8202/health 2>/dev/null || true)
        if [ -n "$local_health" ]; then
            local health_proposer
            health_proposer=$(printf '%s' "$local_health" | python3 -c 'import json,sys; print(json.load(sys.stdin).get("proposer_id",""))' 2>/dev/null || true)
            if [ -n "$health_proposer" ]; then
                success "Hub proposer active: $health_proposer"
            else
                warning "Local /health did not return a proposer_id — hub block production will fail"
            fi
        else
            warning "Could not reach local blockchain /health for proposer check"
        fi
        return 0
    fi

    log "Verifying follower/customer boarding..."

    local hub_proposer_id hub_rpc_url hub_discovery_url default_peer_url
    hub_proposer_id=$(_env_val HUB_PROPOSER_ID)
    hub_rpc_url=$(_env_val HUB_BLOCKCHAIN_RPC_URL)
    hub_discovery_url=$(_env_val HUB_DISCOVERY_URL)
    default_peer_url=$(_env_val DEFAULT_PEER_RPC_URL)

    if [ -n "$hub_proposer_id" ] && [ -n "$hub_rpc_url" ]; then
        success "Follower boarding configured: HUB_PROPOSER_ID=$hub_proposer_id"
        return 0
    fi

    local hub_base="$hub_discovery_url"
    if [ -z "$hub_base" ] && [ -n "$default_peer_url" ]; then
        hub_base="$default_peer_url"
    fi
    if [ -n "$hub_base" ]; then
        hub_base="${hub_base%/}"
        local hub_rpc="$hub_base/rpc"
        log "Trying to discover hub proposer from $hub_rpc/proposer"
        local hub_proposer
        hub_proposer=$(curl -sfL --max-time 15 "$hub_rpc/proposer" 2>/dev/null | python3 -c 'import json,sys; print(json.load(sys.stdin).get("proposer_id",""))' 2>/dev/null || true)
        if [ -n "$hub_proposer" ]; then
            success "Discovered hub proposer: $hub_proposer — run setup.sh to persist it"
        else
            warning "Could not auto-discover hub proposer from $hub_rpc/proposer"
            warning "Customer payments may fail until HUB_PROPOSER_ID / HUB_BLOCKCHAIN_RPC_URL are set"
        fi
    else
        warning "No HUB_DISCOVERY_URL or DEFAULT_PEER_RPC_URL configured; cannot verify boarding"
    fi
}

# ----------------------------------------------------------------------------
# Step 7b: Fast-forward the aitbc-ops companion checkout
#
# The ops checkout ($AITBC_OPS_ROOT, default /opt/aitbc-ops) is a separate
# private repo created by the repo split. update.sh already *invokes* helpers
# from it (render-website.sh, deploy-rules.sh) but until now never refreshed
# it, so fleet ops checkouts silently drifted behind origin/main and the next
# fleet-corpus change would never deploy. Ops units are symlinks into the
# checkout, so new content goes live on the next timer run — no
# daemon-reload or service restart is needed here.
#
# This step is strictly best-effort: dev hosts have no checkout (clean skip),
# and ANY git failure — fetch error, dirty tree refusing ff, missing upstream,
# diverged history — warns and continues. The product update must never be
# held hostage by ops-repo state. It runs even under --no-pull: that flag
# skips the product pull only, and this is a different repo.
# ----------------------------------------------------------------------------
update_ops_checkout() {
    if ! git -C "$AITBC_OPS_ROOT" rev-parse --git-dir >/dev/null 2>&1; then
        log "No git checkout at $AITBC_OPS_ROOT — skipping aitbc-ops refresh"
        return 0
    fi

    log "Step 7b: Refreshing aitbc-ops checkout at $AITBC_OPS_ROOT..."

    # Resolve the upstream first so the fetch targets the right remote; fleet
    # clones track origin/main, and @{u} covers a differently-configured one.
    local upstream
    upstream=$(git -C "$AITBC_OPS_ROOT" rev-parse --abbrev-ref '@{u}' 2>/dev/null || true)
    [ -n "$upstream" ] || upstream="origin/main"
    local ops_remote="origin"
    case "$upstream" in
        */*) ops_remote="${upstream%%/*}" ;;
    esac

    local ops_remote_url
    ops_remote_url=$(git -C "$AITBC_OPS_ROOT" remote get-url "$ops_remote" 2>/dev/null || true)
    if [ -n "$ops_remote_url" ] && ! aitbc_git_check_transport "$ops_remote_url" "aitbc-ops remote '$ops_remote'"; then
        warning "aitbc-ops remote uses plaintext http — ops checkout left unchanged (set AITBC_ALLOW_INSECURE_HTTP=1 to override)"
        return 0
    fi

    if ! git -C "$AITBC_OPS_ROOT" fetch "$ops_remote" >/dev/null 2>&1; then
        warning "git fetch $ops_remote failed in $AITBC_OPS_ROOT — ops checkout left unchanged"
        return 0
    fi

    local ops_old
    ops_old=$(git -C "$AITBC_OPS_ROOT" rev-parse HEAD)
    if ! aitbc_git_verify_range "$AITBC_OPS_ROOT" "$ops_old" "$upstream" "aitbc-ops update"; then
        warning "aitbc-ops incoming commits failed signature verification — checkout left unchanged"
        return 0
    fi

    local behind
    behind=$(git -C "$AITBC_OPS_ROOT" rev-list --count "HEAD..$upstream" 2>/dev/null || true)
    case "$behind" in
        ''|*[!0-9]*)
            warning "could not compare HEAD with $upstream in $AITBC_OPS_ROOT — ops checkout left unchanged"
            return 0
            ;;
    esac
    if [ "$behind" -eq 0 ]; then
        log "aitbc-ops checkout already up to date ($upstream)"
        return 0
    fi

    if git -C "$AITBC_OPS_ROOT" merge --ff-only "$upstream" >/dev/null 2>&1; then
        success "aitbc-ops checkout fast-forwarded $behind commit(s) to $upstream"
    else
        warning "git merge --ff-only $upstream failed in $AITBC_OPS_ROOT (dirty tree or diverged history) — resolve manually"
    fi
}

# ----------------------------------------------------------------------------
# Step 8: Summary + manual follow-up reminders
# ----------------------------------------------------------------------------
print_summary() {
    local role
    role=$(get_node_role)
    echo ""
    echo "=== AITBC UPDATE COMPLETE ==="
    echo "  Node role:  $role"
    echo "  Repo:       $AITBC_ROOT  ($(git -C "$AITBC_ROOT" rev-parse --short HEAD 2>/dev/null))"
    echo "  Remote:     $GIT_REMOTE"
    echo "  Venv:       $VENV_DIR"
    echo ""
    if [ "${DO_RESTART}" = "true" ]; then
        echo "  Services restarted and health-checked."
    else
        echo "  Services NOT restarted (--no-restart). Apply manually if needed:"
        echo "    sudo systemctl restart aitbc-*"
    fi
    if [ "${DO_MIGRATE}" = "true" ]; then
        echo "  DB migrations run automatically (see Step 5 output above)."
    else
        echo "  DB migrations NOT run (--no-migrate). Apply manually if needed (see below)."
    fi
    echo ""
    echo "  Manual follow-ups to consider:"
    # Discovered, not hardcoded: this list read "blockchain-node, pool-hub, governance,
    # trading" long after coordinator-api, edge and gpu had gained an alembic.ini.
    echo "    - DB migrations (alembic) — services with alembic.ini:"
    local ini svc
    while IFS= read -r ini; do
        svc=$(basename "$(dirname "$ini")")
        [ "$svc" = "blockchain-node" ] && continue
        echo "        cd $AITBC_ROOT/apps/$svc && PYTHONPATH=src ../../venv/bin/alembic upgrade head"
    done < <(find "$AITBC_ROOT/apps" -maxdepth 3 -name "alembic.ini" 2>/dev/null | sort)
    echo "      blockchain-node is per-island — name the database, and stop the node first."
    echo "      Its default target is /var/lib/aitbc/data/chain.db, which no node uses:"
    local island_db
    for island_db in /var/lib/aitbc/data/*/chain.db; do
        [ -e "$island_db" ] || continue
        echo "        DATABASE_URL=sqlite:///$island_db \\"
        echo "          $AITBC_ROOT/venv/bin/alembic -c $AITBC_ROOT/apps/blockchain-node/alembic.ini upgrade head"
    done
    echo "    - Review changed config templates in examples/ vs /etc/aitbc/"
    echo "    - If nginx configs changed, update both container + host proxy:"
    echo "        Container: /opt/aitbc/examples/nginx/nginx-*.conf.example"
    echo "        Host proxy: /opt/aitbc/examples/nginx/nginx-*-proxy.conf.example"
    echo "        See: /opt/aitbc/examples/nginx/README.md"
    echo "    - Check logs for all running aitbc services:"
    echo "        journalctl -u 'aitbc-*' -n 50 --no-pager --since '5 min ago'"
    echo "      Or per-service, e.g.:"
    echo "        journalctl -u aitbc-blockchain-node -n 50 --no-pager"
    echo "        journalctl -u aitbc-trading -n 50 --no-pager"
    echo "        journalctl -u aitbc-governance -n 50 --no-pager"
    echo "        journalctl -u aitbc-pool-hub -n 50 --no-pager"
    echo ""
}

# ----------------------------------------------------------------------------
# Main
# ----------------------------------------------------------------------------
main() {
    parse_args "$@"
    echo "=== AITBC UPDATE STARTED ==="
    log "AITBC_ROOT=$AITBC_ROOT"

    check_root
    check_repo

    # Deploy-log bookkeeping: capture the start SHA once the repo is confirmed,
    # and always emit one line on exit — covering success, abort, and early
    # exits like the no-changes fast path below.
    DEPLOY_ARGS="$*"
    DEPLOY_START_SHA=$(git -C "$AITBC_ROOT" rev-parse --short HEAD 2>/dev/null || echo "?")
    trap 'record_deploy' EXIT

    if [ "$DO_BACKUP" = "true" ]; then
        # Non-zero only under --require-backup: abort before touching the tree.
        run_pre_update_backup || exit 1
    else
        log "Skipping pre-update backup (--skip-backup)"
    fi

    if [ "$DO_PULL" = "true" ]; then
        do_git_pull || exit 1
        if [ "${NO_CHANGES:-false}" = "true" ] && [ "$DO_RESTART" = "false" ] && [ "$DO_MIGRATE" = "false" ]; then
            # The ops checkout is a different repo — refresh it even on the
            # product no-op fast path (best-effort, never fatal).
            update_ops_checkout
            success "No changes, --no-restart and --no-migrate set — nothing to do"
            exit 0
        fi
    else
        log "Skipping git pull (--no-pull)"
        NO_CHANGES=false
    fi

    # sync_venv is a gating step: a failed venv sync (missing packages, broken
    # interpreter) must stop the update here — relinking units and restarting
    # services into a broken venv is how a routine pull takes a node down.
    sync_venv || exit 1
    harden_code_tree_ownership
    # relink_systemd aborts the update when a previously-linked aitbc-* unit
    # vanished — continuing into restarts with units dropped is worse than
    # stopping here.
    relink_systemd || exit 1
    enable_services
    ensure_env_files
    ensure_aitbc_wrapper
    ensure_monitor_log_files
    ensure_logrotate_config
    ensure_consensus_env_defaults
    ensure_gossip_defaults
    ensure_validator_secrets_scope
    render_website_files
    deploy_prometheus_rules

    if [ "$DO_MIGRATE" = "true" ]; then
        run_migrations || exit 1
    else
        log "Skipping DB migrations (--no-migrate)"
    fi

    local services_down=0
    if [ "$DO_RESTART" = "true" ]; then
        restart_services
        run_health_check
        verify_services_stayed_up || services_down=1
    else
        log "Skipping service restart and health check (--no-restart)"
    fi

    # Ops-checkout refresh runs last: it is best-effort and independent of the
    # product update outcome ordering above (and of --no-pull — different repo).
    update_ops_checkout

    print_summary
    if [ "$services_down" -eq 0 ]; then
        success "Update finished"
    else
        warning "Update finished WITH DOWN SERVICES — do not treat this as success"
    fi

    agent_print_followup
    return "$services_down"
}

# Run main only when executed directly; sourcing the file exposes its
# functions for tests without triggering the update.
if [[ "${BASH_SOURCE[0]:-$0}" == "${0}" ]]; then
    main "$@"
    # update.sh can rewrite itself in step 1 (git pull replaces this file
    # while bash holds it open at a byte offset). After main returns, bash
    # would resume reading at that offset in the NEW file and could execute
    # stray text. Exit inside the guard — never when sourced — so nothing
    # after this line can ever run stale.
    exit $?
fi
