#!/bin/bash

# AITBC Local Setup Script
# Sets up AITBC services on a new host with systemd

set -e

# Public mirror and canonical Gitea source.
# Default setup uses the public GitHub mirror; use --gitea <url> or
# AITBC_GITEA_REMOTE for the canonical operator source. The Gitea URL is
# operator-private and intentionally not in the repo — a gitea.invalid value
# would be the public-scrub placeholder and can never resolve.
GITHUB_REMOTE="https://github.com/oib/AITBC.git"
GITEA_REMOTE="${AITBC_GITEA_REMOTE:-}"

# Path overrides — the AITBC_*_DIR convention shared with update.sh,
# run-migrations.sh and link-systemd.sh. They relocate every path this
# script reads and writes so pins/tests can point it at a scratch tree
# (INC-NODE2-BACKUP-HISTORY-LOST-1 precedent: deploy scripts are never run
# against real /var//etc in tests). They do NOT make a run sandbox-safe:
# systemctl/useradd/apt/chown still hit the real system.
AITBC_ROOT="${AITBC_ROOT:-/opt/aitbc}"
AITBC_ETC_DIR="${AITBC_ETC_DIR:-/etc/aitbc}"
AITBC_SYSTEMD_DIR="${AITBC_SYSTEMD_DIR:-/etc/systemd/system}"
AITBC_TMPFILES_DIR="${AITBC_TMPFILES_DIR:-/etc/tmpfiles.d}"
AITBC_DATA_DIR="${AITBC_DATA_DIR:-/var/lib/aitbc}"
AITBC_LOG_DIR="${AITBC_LOG_DIR:-/var/log/aitbc}"
AITBC_RUN_DIR="${AITBC_RUN_DIR:-/run/aitbc}"
AITBC_BIN_DIR="${AITBC_BIN_DIR:-/usr/local/bin}"
AITBC_MEMINFO="${AITBC_MEMINFO:-/proc/meminfo}"

# Parse command line arguments
OPEN_ISLAND_HUB=""
NODE_ID=""
SKIP_INTERACTIVE=false
FORCE_SETUP=false
SETUP_DRY_RUN=false
USE_GITEA=false
GITEA_REMOTE_ARG=""

while [[ $# -gt 0 ]]; do
    case $1 in
        --open-island)
            OPEN_ISLAND_HUB="$2"
            SKIP_INTERACTIVE=true
            shift 2
            ;;
        --remote)
            AITBC_GIT_REMOTE="$2"
            shift 2
            ;;
        --gitea)
            USE_GITEA=true
            # --gitea may be followed by a custom URL, or by another flag.
            if [ $# -gt 1 ] && [[ "$2" != --* ]]; then
                GITEA_REMOTE_ARG="$2"
                shift 2
            else
                GITEA_REMOTE_ARG=""
                shift
            fi
            ;;
        --node-id)
            NODE_ID="$2"
            shift 2
            ;;
        --force)
            FORCE_SETUP=true
            shift
            ;;
        --dry-run)
            SETUP_DRY_RUN=true
            shift
            ;;
        --help)
            echo "Usage: $0 [OPTIONS]"
            echo ""
            echo "Options:"
            echo "  --open-island HUB_URL  Configure as follower to specified hub (non-interactive)"
            echo "  --node-id NODE_ID      Set node identity (required with --open-island)"
            echo "  --gitea <URL>          Clone/pull from the canonical Gitea repo (or set AITBC_GITEA_REMOTE)"
            echo "  --remote URL           Git remote to clone from (overrides --gitea and the default)"
            echo "  --force                Re-run full setup even if already installed"
            echo "  --dry-run              Print resolved paths and exit (no system mutation)"
            echo "  --help                 Show this help message"
            echo ""
            echo "Examples:"
            echo "  $0 --open-island https://hub.example.net --node-id my-node"
            echo "  $0 --gitea"
            echo "  $0 --gitea https://gitea.example.com/oib/aitbc.git"
            exit 0
            ;;
        *)
            echo "Unknown option: $1"
            echo "Use --help for usage information"
            exit 1
            ;;
    esac
done

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# ../utils, not ./utils: this script lives in scripts/deployment/ and the helper is in
# scripts/utils/. The old path never existed, so the `if [ ! -f ]` below was always true and
# every run silently curl'd deploy_common.sh from GitHub main instead -- meaning setup ran a
# copy of the helper that had nothing to do with the checkout being deployed, and a local edit
# to it did nothing. The download stays as a fallback for piped-from-curl installs.
DEPLOY_COMMON_PATH="$SCRIPT_DIR/../utils/deploy_common.sh"
DEPLOY_COMMON_TEMP=""

if [ ! -f "$DEPLOY_COMMON_PATH" ]; then
    DEPLOY_COMMON_TEMP="$(mktemp)"
    if ! curl -fsSL "https://raw.githubusercontent.com/oib/AITBC/main/scripts/utils/deploy_common.sh" -o "$DEPLOY_COMMON_TEMP"; then
        rm -f "$DEPLOY_COMMON_TEMP"
        echo "[ERROR] Failed to load shared deployment helper"
        exit 1
    fi

    DEPLOY_COMMON_PATH="$DEPLOY_COMMON_TEMP"
    trap 'rm -f "$DEPLOY_COMMON_TEMP"' EXIT
fi

# shellcheck disable=SC1090
source "$DEPLOY_COMMON_PATH"

# #4094 (DEPLOY-FETCH-UNSIGNED-HTTP-1): transport + signature guards for the
# clone/fetch paths below. Same local-then-curl fallback as deploy_common.
GIT_UPDATE_GUARD_PATH="$SCRIPT_DIR/git-update-guard.sh"
GIT_UPDATE_GUARD_TEMP=""
if [ ! -f "$GIT_UPDATE_GUARD_PATH" ]; then
    GIT_UPDATE_GUARD_TEMP="$(mktemp)"
    if ! curl -fsSL "https://raw.githubusercontent.com/oib/AITBC/main/scripts/deployment/git-update-guard.sh" -o "$GIT_UPDATE_GUARD_TEMP"; then
        rm -f "$GIT_UPDATE_GUARD_TEMP"
        echo "[ERROR] Failed to load git update guard"
        exit 1
    fi
    GIT_UPDATE_GUARD_PATH="$GIT_UPDATE_GUARD_TEMP"
    trap 'rm -f "$DEPLOY_COMMON_TEMP" "$AGENT_FOLLOWUP_TEMP" "$GIT_UPDATE_GUARD_TEMP"' EXIT
fi
# shellcheck disable=SC1090
source "$GIT_UPDATE_GUARD_PATH"

# Load the agent follow-up helper, with the same curl fallback.
AGENT_FOLLOWUP_PATH="$SCRIPT_DIR/../utils/agent_followup.sh"
AGENT_FOLLOWUP_TEMP=""
if [ ! -f "$AGENT_FOLLOWUP_PATH" ]; then
    AGENT_FOLLOWUP_TEMP="$(mktemp)"
    if curl -fsSL "https://raw.githubusercontent.com/oib/AITBC/main/scripts/utils/agent_followup.sh" -o "$AGENT_FOLLOWUP_TEMP" 2>/dev/null; then
        AGENT_FOLLOWUP_PATH="$AGENT_FOLLOWUP_TEMP"
        # shellcheck disable=SC2064
        trap "rm -f \"$DEPLOY_COMMON_TEMP\" \"$AGENT_FOLLOWUP_TEMP\"" EXIT
    else
        rm -f "$AGENT_FOLLOWUP_TEMP"
        AGENT_FOLLOWUP_PATH=""
    fi
fi

if [ -n "$AGENT_FOLLOWUP_PATH" ] && [ -f "$AGENT_FOLLOWUP_PATH" ]; then
    # shellcheck disable=SC1090
    source "$AGENT_FOLLOWUP_PATH"
    agent_followup_init

    # Record warnings/errors so the end-of-run summary can ask the agent to investigate.
    __setup_warning() {
        agent_record_warning "$*"
        echo -e "${YELLOW}[$(date +'%Y-%m-%d %H:%M:%S')] ⚠${NC} $*" >&2
    }
    __setup_error() {
        agent_record_error "$*"
        echo -e "${RED}[$(date +'%Y-%m-%d %H:%M:%S')] ✗${NC} $*" >&2
        agent_print_followup
        exit 1
    }
    warning() { __setup_warning "$@"; }
    error()   { __setup_error "$@"; }

    # Catch any set -e / command failures that did not go through the error() function.
    __setup_err_trap() {
        local exit_code=$?
        agent_record_error "Command failed: $BASH_COMMAND (exit $exit_code)"
    }
    trap '__setup_err_trap' ERR
    # Ensure the follow-up block is printed whenever the script exits, even early.
    trap 'agent_print_followup' EXIT
fi

HEALTH_CHECK_SCRIPT="${AITBC_ROOT}/scripts/monitoring/health_check.sh"
LEGACY_HEALTH_CHECK_PATH="${AITBC_ROOT}/health-check.sh"

# Determine the node role from config for service selection
# Roles: hub, follower, shop, customer
get_node_role() {
    local blockchain_mode="" market_role="" hardware_profile=""
    # #2787: parse env files via systemd-env, never source them — `source`
    # executes $(...), backticks and unbalanced quotes inside files that
    # carry key material. node.env overrides blockchain.env per key, the
    # same precedence the old source order gave.
    local _env_reader="${AITBC_ROOT}/scripts/utils/systemd-env.sh"
    local _f _v
    for _f in "${AITBC_ETC_DIR}/blockchain.env" "${AITBC_ETC_DIR}/node.env"; do
        [ -f "$_f" ] || continue
        _v=$("$_env_reader" get "$_f" BLOCKCHAIN_MODE 2>/dev/null || true); [ -n "$_v" ] && blockchain_mode="$_v"
        _v=$("$_env_reader" get "$_f" MARKET_ROLE 2>/dev/null || true); [ -n "$_v" ] && market_role="$_v"
        _v=$("$_env_reader" get "$_f" HARDWARE_PROFILE 2>/dev/null || true); [ -n "$_v" ] && hardware_profile="$_v"
    done
    unset _f _v _env_reader

    if [ "$blockchain_mode" = "hub" ]; then
        echo "hub"
    elif [ "$market_role" = "shop" ] && [ "$hardware_profile" = "gpu" ]; then
        echo "shop"
    elif [ "$market_role" = "customer" ]; then
        echo "customer"
    else
        echo "follower"
    fi
}

# Get the list of services to enable/start for a given node role
# Usage: get_services_for_role <role>
# Outputs space-separated service names (without .service suffix)
get_services_for_role() {
    local role="${1:-follower}"

    # Base services — always enabled on every node
    local base_services=(
        aitbc-blockchain-node
        aitbc-blockchain-rpc
        aitbc-wallet
        aitbc-recovery
        aitbc-monitoring
        aitbc-backup.timer
        aitbc-trading
        aitbc-governance
    )

    # Hub-specific services
    local hub_services=(
        aitbc-blockchain-p2p
        aitbc-coordinator-api
        aitbc-api-gateway
        aitbc-exchange
        aitbc-market
        aitbc-bridge-monitor
        aitbc-blockchain-event-bridge
        aitbc-agent-coordinator
        aitbc-blockchain-explorer
    )

    # Follower-specific services (in addition to base)
    local follower_services=(
        aitbc-blockchain-explorer
    )

    # Shop-specific services (GPU provider, in addition to base)
    # coordinator-api is required by the miner (COORDINATOR_URL=http://localhost:8203)
    # edge provides the edge compute API for GPU job dispatch
    # pool-hub manages mining pools (join/leave, miner registration)
    # market is deliberately absent (#4563): market is hub-side, never a
    # shop-local copy — a local market would run a divergent database
    # (island listings live on the hub) and edge reaches the island market
    # through MARKET_URL like every other cross-service endpoint. The stale
    # "needed by edge" comment came from the fallback default in edge's
    # config, which pointed at a localhost market port; a hub+shop node
    # still gets market through hub_services. (Drift incident 2026-12-09:
    # the shop redeploy enabled aitbc-market on node2, where it ran a
    # divergent empty market for two days.)
    local shop_services=(
        aitbc-gpu
        aitbc-miner
        aitbc-coordinator-api
        aitbc-edge
        aitbc-pool-hub
    )

    # Customer nodes: base only (interacts with hub via CLI)
    # No additional services

    local services=("${base_services[@]}")

    case "$role" in
        hub)
            services+=("${hub_services[@]}")
            ;;
        follower)
            services+=("${follower_services[@]}")
            ;;
        shop)
            services+=("${shop_services[@]}")
            # Shop nodes also need sync (they follow a hub)
            services+=("${follower_services[@]}")
            ;;
        customer)
            # Customer nodes: base only
            ;;
        *)
            warning "Unknown role '$role', defaulting to follower services"
            services+=("${follower_services[@]}")
            ;;
    esac

    echo "${services[@]}"
}

# Validate hub connection (only relevant for follower nodes)
validate_hub_connection() {
    if [ "$SKIP_INTERACTIVE" = true ] && [ -n "$OPEN_ISLAND_HUB" ]; then
        log "Validating connection to hub: $OPEN_ISLAND_HUB"
        if curl -sf "$OPEN_ISLAND_HUB/health" >/dev/null 2>&1; then
            success "Hub connection validated: $OPEN_ISLAND_HUB"
        else
            warning "Could not reach hub at $OPEN_ISLAND_HUB — services will retry on startup"
        fi
    else
        log "Skipping hub connection validation (hub node or interactive mode)"
    fi
}

# Check prerequisites
# Fetch a remote installer, show what will run, and require confirmation before piping it
# into a root shell.
#
# This was `curl -fsSL <url> | bash -` in three places: a remote script executed as root,
# sight unseen, with no integrity check. A compromised or MITM'd endpoint owns the host.
# NodeSource publishes no checksum for these setup scripts, so the honest control is to
# download, show the operator its hash and size, and require confirmation -- not to
# pretend a checksum exists.
run_remote_installer() {
    local url="$1"
    local tmp
    tmp="$(mktemp)"

    if ! curl -fsSL --proto '=https' --tlsv1.2 "$url" -o "$tmp"; then
        rm -f "$tmp"
        error "Failed to download installer from $url"
    fi

    echo "Downloaded installer from $url"
    echo "  lines:  $(wc -l < "$tmp")"
    echo "  sha256: $(sha256sum "$tmp" | cut -d' ' -f1)"

    if [[ "${SETUP_ASSUME_YES:-}" != "yes" ]]; then
        if [[ ! -t 0 ]]; then
            rm -f "$tmp"
            error "Refusing to run a remote installer non-interactively; set SETUP_ASSUME_YES=yes to allow"
        fi
        read -r -p "Run this installer as root? [y/N] " _reply
        if [[ "$_reply" != "y" && "$_reply" != "Y" ]]; then
            rm -f "$tmp"
            error "Installer execution declined"
        fi
    fi

    bash "$tmp"
    local status=$?
    rm -f "$tmp"
    return $status
}

check_prerequisites() {
    log "Checking prerequisites..."

    # Install missing prerequisites
    local missing=()
    for cmd in python3 pip3 git systemctl curl node npm postgresql psql redis-server redis-cli; do
        if ! command -v "$cmd" >/dev/null 2>&1; then
            missing+=("$cmd")
        fi
    done

    # Check for python3-venv package (not a command, but a package)
    if ! python3 -m venv --help >/dev/null 2>&1; then
        missing+=("python3-venv")
    fi

    if [ "${#missing[@]}" -gt 0 ]; then
        log "Installing missing prerequisites: ${missing[*]}"

        # Detect package manager
        if command -v apt-get >/dev/null 2>&1; then
            apt-get update -qq
            for cmd in "${missing[@]}"; do
                case "$cmd" in
                    python3)
                        apt-get install -y python3 python3-pip python3-venv
                        ;;
                    pip3)
                        apt-get install -y python3-pip
                        ;;
                    git)
                        apt-get install -y git
                        ;;
                    systemctl)
                        apt-get install -y systemd
                        ;;
                    node)
                        # Install Node.js 24.x from NodeSource
                        run_remote_installer "https://deb.nodesource.com/setup_24.x"
                        apt-get install -y nodejs
                        ;;
                    npm)
                        # npm comes with nodejs
                        run_remote_installer "https://deb.nodesource.com/setup_24.x"
                        apt-get install -y nodejs
                        ;;
                    postgresql)
                        apt-get install -y postgresql postgresql-contrib
                        ;;
                    psql)
                        apt-get install -y postgresql-client
                        ;;
                    python3-venv)
                        apt-get install -y python3-venv
                        ;;
                    curl)
                        apt-get install -y curl
                        ;;
                    redis-server)
                        apt-get install -y redis-server
                        ;;
                    redis-cli)
                        apt-get install -y redis-tools
                        ;;
                    libpq-dev)
                        apt-get install -y libpq-dev
                        ;;
                esac
            done
        elif command -v yum >/dev/null 2>&1; then
            yum install -y python3 python3-pip python3-venv git curl systemd postgresql postgresql-server postgresql-contrib redis postgresql-devel
            # Install Node.js 24.x
            run_remote_installer "https://rpm.nodesource.com/setup_24.x"
            yum install -y nodejs
        else
            error "Unsupported package manager. Please install manually: ${missing[*]}"
        fi

        log "Prerequisites installed"
    fi

    # Verify versions after installation
    python_version=$(python3 -c "import sys; print(f'{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}')")
    # AITBC pins exactly Python 3.13.5 — requirements markers are
    # python_full_version == "3.13.5", so any other interpreter would
    # install nothing and fail obscurely later.
    if [ "$python_version" != "3.13.5" ]; then
        error "Python $python_version found; AITBC requires exactly 3.13.5"
    fi

    node_version=$(node -v | sed 's/v//')
    require_min_version "$node_version" "24.14.0" "Node.js"

    success "Prerequisites check passed"
}

# Clone repository
clone_repo() {
    log "Cloning AITBC repository..."

    # Check if repository already exists
    if [ -d "${AITBC_ROOT}/.git" ]; then
        if [ "$FORCE_SETUP" = true ]; then
            log "Refreshing existing checkout at ${AITBC_ROOT} (--force)..."
            (
                cd "${AITBC_ROOT}" || exit 1
                git fetch --all --prune || error "git fetch failed in ${AITBC_ROOT}"
                if git show-ref --verify --quiet refs/remotes/origin/main; then
                    # #4094: same provenance check as update.sh before merging.
                    local _prev _url
                    _prev=$(git rev-parse HEAD)
                    _url=$(git remote get-url origin 2>/dev/null || true)
                    [ -n "$_url" ] && ! aitbc_git_check_transport "$_url" "origin remote" && \
                        error "origin remote uses plaintext http — set AITBC_ALLOW_INSECURE_HTTP=1 to override" || true
                    aitbc_git_verify_range "${AITBC_ROOT}" "$_prev" origin/main "setup --force refresh" || \
                        error "incoming commits failed signature verification (AITBC_UPDATE_SIGVERIFY=require)"
                    git merge --ff-only origin/main || error "non-fast-forward checkout; resolve manually"
                else
                    warning "origin/main missing after fetch — leaving checkout unchanged"
                fi
            )
            success "Repository refreshed at ${AITBC_ROOT}"
        else
            success "AITBC repository already exists, skipping clone"
        fi
        return 0
    fi

    # Default to the public GitHub mirror so the public setup path works
    # without access to the private Gitea. Use --gitea or AITBC_GIT_REMOTE
    # to pull from the canonical operator source.
    local git_remote="$GITHUB_REMOTE"
    if [ "$USE_GITEA" = true ]; then
        git_remote="${GITEA_REMOTE_ARG:-$GITEA_REMOTE}"
        if [ -z "$git_remote" ]; then
            error "--gitea needs the canonical Gitea URL: pass --gitea <url> or set AITBC_GITEA_REMOTE (the URL is operator-private and not published in the repo)"
        fi
    fi
    git_remote="${AITBC_GIT_REMOTE:-$git_remote}"
    case "$git_remote" in
        *.invalid*) error "Refusing to clone from a scrub-placeholder remote: $git_remote" ;;
    esac
    # #4094: plaintext http clone of code later executed as root is a MITM
    # → RCE path. Refuse unless deliberately overridden.
    if ! aitbc_git_check_transport "$git_remote" "clone remote"; then
        error "Set AITBC_ALLOW_INSECURE_HTTP=1 to override (not recommended)"
    fi

    # Clone repository into the configured root (scratch-tree safe).
    local parent name
    parent="$(dirname "${AITBC_ROOT}")"
    name="$(basename "${AITBC_ROOT}")"
    mkdir -p "${parent}"
    cd "${parent}" || error "Cannot cd to ${parent}"
    git clone "$git_remote" "${name}" || error "Failed to clone repository"

    cd "${AITBC_ROOT}" || error "Cannot cd to ${AITBC_ROOT}"
    # #4094: warn (default) or fail (AITBC_UPDATE_SIGVERIFY=require) on an
    # unsigned/untrusted freshly-cloned HEAD before any of it is executed.
    if ! aitbc_git_verify_head "${AITBC_ROOT}" HEAD "fresh clone"; then
        error "cloned HEAD failed signature verification (AITBC_UPDATE_SIGVERIFY=require)"
    fi
    # Ensure both the canonical Gitea and the GitHub public mirror are available
    # as named remotes, whichever one was used as the clone source.
    local origin_url
    origin_url=$(git config --local --get remote.origin.url 2>/dev/null || echo "")

    if ! git remote | grep -q '^github$'; then
        git remote add github "$GITHUB_REMOTE" 2>/dev/null || warning "Failed to add GitHub mirror (non-fatal)"
        git remote set-url --push github no_push 2>/dev/null || warning "Failed to disable github push (non-fatal)"
    fi
    if ! git remote | grep -q '^gitea$'; then
        # Add a `gitea` named remote only when a real canonical URL is known
        # and origin is not already it — an empty/scrub-placeholder URL must
        # never be written into a node's git config (update.sh --gitea reads
        # this remote back).
        local gitea_url="${GITEA_REMOTE_ARG:-$GITEA_REMOTE}"
        if [ -n "$gitea_url" ] && [ "$origin_url" != "$gitea_url" ]; then
            git remote add gitea "$gitea_url" 2>/dev/null || warning "Failed to add Gitea remote (non-fatal)"
        fi
    fi
    # Never store tokens or passwords in the remote URL. If the user passed a
    # credential-included URL via --remote, warn loudly so they can remove it and
    # switch to git-credential-store / ~/.gitea_token / GITEA_TOKEN.
    if git config --local --get remote.origin.url 2>/dev/null | grep -q '@'; then
        warning "origin remote URL still contains credentials (user:token@host)."
        warning "Remove them with: git remote set-url origin <URL-without-credentials>"
        warning "Then provide the token via git credential helper or ~/.gitea_token."
    fi

    success "Repository cloned successfully"
}

# Setup runtime directories
setup_runtime_directories() {
    log "Setting up runtime directories..."

    # Create standard Linux directories
    directories=(
        "${AITBC_DATA_DIR}"
        "${AITBC_DATA_DIR}/keystore"
        "${AITBC_DATA_DIR}/keystore/config"
        "${AITBC_DATA_DIR}/keystore/passwords"
        "${AITBC_DATA_DIR}/data"
        "${AITBC_LOG_DIR}"
        "${AITBC_ETC_DIR}"
        "${AITBC_ETC_DIR}/credentials"
        "${AITBC_RUN_DIR}/secrets"
    )

    for dir in "${directories[@]}"; do
        mkdir -p "$dir"
        log "Created directory: $dir"
    done

    # Set permissions
    #
    # ${AITBC_DATA_DIR} is setgid group-writable, NOT 755, because the API key store lives at
    # its top level: aitbc/auth/api_key.py defaults to ${AITBC_DATA_DIR}/api_keys.json and takes
    # a filelock on <path>.lock beside it. filelock unlinks that lock on release, so the lock
    # is created fresh on every acquisition -- which needs write permission on the *directory*,
    # not just on api_keys.json. With 755 root:root, every service running as `aitbc` that
    # imports aitbc.auth dies at import time with
    #     PermissionError: [Errno 13] Permission denied: '/var/lib/aitbc/api_keys.json.lock'
    # and systemd restart-loops it. That took down coordinator-api, pool-hub, gpu, market
    # and trading simultaneously, since APIKeyManager() is instantiated at module scope.
    # The setgid bit keeps new entries in the aitbc group so this cannot drift back.
    chmod 2775 ${AITBC_DATA_DIR}

    # If island credentials already exist (or are created later by node join),
    # keep them owned by the runtime aitbc user. The file is the node's identity
    # and must remain 0600; root can still read it when needed.
    if [ -f "${AITBC_DATA_DIR}/island_credentials.json" ]; then
        chown aitbc:aitbc ${AITBC_DATA_DIR}/island_credentials.json 2>/dev/null || true
        chmod 0600 ${AITBC_DATA_DIR}/island_credentials.json
    fi

    chmod 700 ${AITBC_DATA_DIR}/keystore  # Secure keystore
    chmod 700 ${AITBC_DATA_DIR}/keystore/config
    chmod 700 ${AITBC_DATA_DIR}/keystore/passwords
    chmod 755 ${AITBC_DATA_DIR}/data
    chmod 755 ${AITBC_LOG_DIR}
    chmod 755 ${AITBC_ETC_DIR}
    chmod 700 ${AITBC_ETC_DIR}/credentials  # Secure credentials
    chmod 700 ${AITBC_RUN_DIR}/secrets  # Runtime secrets (tmpfs)

    # Set ownership
    # Group is aitbc so the services can create api_keys.json.lock here (see chmod above).
    # Owner stays root: keystore/ and credentials/ below remain root-only at 700, so widening
    # the group on the parent does not expose them.
    chown root:aitbc ${AITBC_DATA_DIR} 2>/dev/null || chown root:root ${AITBC_DATA_DIR}
    chown root:root ${AITBC_DATA_DIR}/keystore
    chown root:root ${AITBC_DATA_DIR}/keystore/config
    chown root:root ${AITBC_DATA_DIR}/keystore/passwords
    chown root:root ${AITBC_DATA_DIR}/data
    # Fix data directory permissions for blockchain-node service (runs as aitbc user)
    chown -R aitbc:aitbc ${AITBC_DATA_DIR}/data 2>/dev/null || log "aitbc user not yet created — will chown after service users are set up"
    chown root:root ${AITBC_LOG_DIR}
    chown root:root ${AITBC_ETC_DIR}
    chown root:root ${AITBC_ETC_DIR}/credentials
    chown root:root ${AITBC_RUN_DIR}/secrets

    # Disable Btrfs CoW on data directory to prevent SQLite corruption
    # SQLite expects overwrite-in-place behavior, which conflicts with CoW
    if command -v chattr >/dev/null 2>&1; then
        chattr +C ${AITBC_DATA_DIR} 2>/dev/null || log "Could not disable CoW (not Btrfs or no permissions)"
        log "Disabled Btrfs CoW on ${AITBC_DATA_DIR} to prevent SQLite corruption"
    fi

    # Create README files
    echo "# AITBC Runtime Data Directory" > ${AITBC_DATA_DIR}/README.md
    echo "# Keystore for blockchain keys (SECURE)" > ${AITBC_DATA_DIR}/keystore/README.md
    echo "# Encrypted configuration secrets" > ${AITBC_DATA_DIR}/keystore/config/README.md
    echo "# Encrypted password storage" > ${AITBC_DATA_DIR}/keystore/passwords/README.md
    echo "# Application databases" > ${AITBC_DATA_DIR}/data/README.md
    echo "# Application logs" > ${AITBC_LOG_DIR}/README.md
    echo "# AITBC Configuration Files" > ${AITBC_ETC_DIR}/README.md
    echo "# Secure credential storage (600 permissions)" > ${AITBC_ETC_DIR}/credentials/README.md
    echo "# Runtime secrets (tmpfs, cleared on reboot)" > ${AITBC_RUN_DIR}/secrets/README.md

    success "Runtime directories setup completed"
}

# Setup service users for security isolation
# Install the canonical logrotate stanza. Without it ${AITBC_LOG_DIR}/*.log
# never rotate and grow forever (seen fleet-wide 2026-10).
install_logrotate_config() {
    local src="$SCRIPT_DIR/aitbc-logrotate.conf"
    if ! command -v logrotate >/dev/null 2>&1; then
        warning "logrotate not installed — ${AITBC_LOG_DIR} logs will not rotate"
        return 0
    fi
    if [ -f "$src" ]; then
        install -o root -g root -m 0644 "$src" /etc/logrotate.d/aitbc
        log "Installed logrotate config at /etc/logrotate.d/aitbc"
    fi
}

setup_service_users() {
    log "Setting up service users for security isolation..."

    # Create primary aitbc group (used by all systemd services as Group=aitbc)
    if ! getent group aitbc >/dev/null 2>&1; then
        log "Creating aitbc group..."
        groupadd aitbc || warning "Failed to create aitbc group (may already exist)"
    else
        log "aitbc group already exists"
    fi

    # Create primary aitbc user (all services run as User=aitbc)
    if ! id aitbc >/dev/null 2>&1; then
        log "Creating aitbc user (primary service user)..."
        useradd -r -s /bin/false -g aitbc -d ${AITBC_ROOT} aitbc || warning "Failed to create aitbc user (may already exist)"
    else
        log "aitbc user already exists"
    fi

    # Create service group for supplementary isolation
    if ! getent group aitbc-services >/dev/null 2>&1; then
        log "Creating aitbc-services group..."
        groupadd aitbc-services || warning "Failed to create aitbc-services group (may already exist)"
    else
        log "aitbc-services group already exists"
    fi

    # Create specialized service users for security isolation
    service_users=(
        "aitbc-public:Public exposure services (API Gateway, Edge, Whisper)"
        "aitbc-internal:Internal services (Market, Agent, Agent Coordinator)"
        "aitbc-blockchain:Blockchain services (Node, P2P, RPC)"
        "aitbc-gpu:GPU service (needs video group)"
        "aitbc-wallet:Wallet service (keystore access)"
    )

    for user_info in "${service_users[@]}"; do
        IFS=':' read -r username description <<< "$user_info"

        if ! id "$username" >/dev/null 2>&1; then
            log "Creating user: $username ($description)"
            useradd -r -s /bin/false -g aitbc-services "$username" || warning "Failed to create user $username (may already exist)"
        else
            log "User $username already exists"
        fi
    done

    # Hermes runs under a private user and group, unlike shared service users.
    if ! getent group aitbc-hermes >/dev/null 2>&1; then
        groupadd --system aitbc-hermes
    fi
    if ! id aitbc-hermes >/dev/null 2>&1; then
        useradd --system --shell /bin/false --gid aitbc-hermes --home-dir "${AITBC_DATA_DIR}/hermes" aitbc-hermes
    fi

    # Add supplementary groups for specialized users
    if id aitbc-gpu >/dev/null 2>&1; then
        log "Adding aitbc-gpu to video group..."
        usermod -a -G video aitbc-gpu 2>/dev/null || warning "Failed to add aitbc-gpu to video group"
    fi

    if id aitbc-public >/dev/null 2>&1; then
        log "Adding aitbc-public to video and audio groups (for whisper)..."
        usermod -a -G video aitbc-public 2>/dev/null || warning "Failed to add aitbc-public to video group"
        usermod -a -G audio aitbc-public 2>/dev/null || warning "Failed to add aitbc-public to audio group"
    fi

    # Create additional directories for service users
    log "Creating service-specific directories..."
    mkdir -p ${AITBC_DATA_DIR}/wallets
    mkdir -p ${AITBC_DATA_DIR}/whisper-cache
    install -d -o aitbc-hermes -g aitbc-hermes -m 0700 "${AITBC_DATA_DIR}/hermes"

    # Set ownership for service-specific directories
    chown -R aitbc-wallet:aitbc-services ${AITBC_DATA_DIR}/wallets
    chown -R aitbc-public:aitbc-services ${AITBC_DATA_DIR}/whisper-cache
    chmod 750 ${AITBC_DATA_DIR}/wallets
    chmod 750 ${AITBC_DATA_DIR}/whisper-cache

    # Fix data directory ownership now that aitbc user exists
    # (setup_runtime_directories runs before this step, so chown may have been skipped)
    chown -R aitbc:aitbc ${AITBC_DATA_DIR}/data 2>/dev/null || true

    # Flat monitor logs sit directly in root-owned ${AITBC_LOG_DIR} while the
    # User=aitbc monitor units append to them. Pre-create (or repair) them
    # aitbc-owned so a manual root run of a monitor script cannot leave a
    # root-owned file that makes every later service run fail with EACCES.
    # Match any absolute LOG_FILE= path the monitor scripts declare (the dir
    # itself is overridable, so don't pin the pattern to one literal).
    grep -hoE 'LOG_FILE="(/[^"]+)"' \
        ${AITBC_ROOT}/scripts/monitoring/*.sh 2>/dev/null | cut -d'"' -f2 | sort -u | \
    while IFS= read -r monitor_log; do
        [ -n "$monitor_log" ] || continue
        if [ -f "$monitor_log" ]; then
            chown aitbc:adm "$monitor_log" 2>/dev/null || true
            chmod 0640 "$monitor_log" 2>/dev/null || true
        else
            install -o aitbc -g adm -m 0640 /dev/null "$monitor_log" 2>/dev/null || true
        fi
    done

    install_logrotate_config

    # Same for the parent: setup_runtime_directories runs before the aitbc group exists, so
    # its `chown root:aitbc ${AITBC_DATA_DIR}` falls back to root:root on a first install. Redo
    # it here or every aitbc.auth importer restart-loops on api_keys.json.lock.
    chown root:aitbc ${AITBC_DATA_DIR} 2>/dev/null || true
    chmod 2775 ${AITBC_DATA_DIR}

    # Island credentials must be owned by the runtime user, mode 0600.
    if [ -f "${AITBC_DATA_DIR}/island_credentials.json" ]; then
        chown aitbc:aitbc ${AITBC_DATA_DIR}/island_credentials.json 2>/dev/null || true
        chmod 0600 ${AITBC_DATA_DIR}/island_credentials.json
    fi

    # Verify the thing that actually breaks, rather than trusting the chmod above.
    # error() exits, so the explanation goes out as warnings first.
    if ! sudo -u aitbc test -w ${AITBC_DATA_DIR}; then
        warning "${AITBC_DATA_DIR} is not writable by the aitbc user."
        warning "Every service importing aitbc.auth fails at import on api_keys.json.lock,"
        warning "and systemd restart-loops it -- coordinator-api, pool-hub, gpu, market, trading."
        error "Fix: chown root:aitbc ${AITBC_DATA_DIR} && chmod 2775 ${AITBC_DATA_DIR}"
    fi

    success "Service users setup completed"
}

# Setup PostgreSQL databases
setup_postgresql_databases() {
    log "Setting up PostgreSQL databases..."

    # Check if PostgreSQL is installed
    if ! command -v psql >/dev/null 2>&1; then
        warning "PostgreSQL is not installed, skipping database setup"
        warning "To install PostgreSQL: apt install postgresql postgresql-contrib"
        return 0
    fi

    # Check if PostgreSQL is running
    if ! systemctl is-active --quiet postgresql.service; then
        log "PostgreSQL service is not running, attempting to start..."
        systemctl start postgresql.service || {
            warning "Failed to start PostgreSQL service"
            warning "To start PostgreSQL manually: systemctl start postgresql.service"
            return 0
        }
        log "PostgreSQL service started successfully"
    fi

    # Use centralized database setup script if available
    if [ -f "${AITBC_ROOT}/scripts/deployment/setup_postgresql_databases.sh" ]; then
        log "Using centralized PostgreSQL setup script..."
        ${AITBC_ROOT}/scripts/deployment/setup_postgresql_databases.sh
    else
        warning "Centralized PostgreSQL setup script not found"
        warning "Creating individual databases manually..."

        # Fallback to individual database creation.
        # coordinator, exchange, wallet, market, trading, gpu and ai
        # services have moved to SQLite and are no longer created here.
        # aitbc_governance is only needed when DB_TYPE=postgresql.
        # aitbc_mempool is only needed when MEMPOOL_BACKEND=database.
        # aitbc_poolhub is required by aitbc-pool-hub.
        databases=(
            "aitbc_governance:aitbc_governance"
            "aitbc_mempool:aitbc_mempool"
            "aitbc_poolhub:poolhub"
        )

        for db_user in "${databases[@]}"; do
            db_name=$(echo "$db_user" | cut -d':' -f1)
            db_user=$(echo "$db_user" | cut -d':' -f2)

            # Generate secure password for this user
            db_password=$(python3 -c "import secrets; print(secrets.token_urlsafe(32))" 2>/dev/null || openssl rand -base64 32 2>/dev/null || echo "$(date +%s)-$(head -c 16 /dev/urandom | xxd -p)")

            # Store password in credentials directory
            echo "$db_password" > "${AITBC_ETC_DIR}/credentials/postgres_${db_user}_password"
            chmod 600 "${AITBC_ETC_DIR}/credentials/postgres_${db_user}_password"

            # Create user if not exists with secure password
            sudo -u postgres psql -c "DO \$\$
            BEGIN
                IF NOT EXISTS (SELECT FROM pg_catalog.pg_roles WHERE rolname = '${db_user}') THEN
                    CREATE USER ${db_user} WITH PASSWORD '${db_password}';
                ELSE
                    ALTER USER ${db_user} WITH PASSWORD '${db_password}';
                END IF;
            END
            \$\$;" 2>/dev/null || true

            # Create database if not exists
            sudo -u postgres psql -c "SELECT 'CREATE DATABASE ${db_name} OWNER ${db_user}' WHERE NOT EXISTS (SELECT FROM pg_database WHERE datname = '${db_name}')\\gexec" 2>/dev/null || true

            # Grant privileges
            sudo -u postgres psql -c "GRANT ALL PRIVILEGES ON DATABASE ${db_name} TO ${db_user};" 2>/dev/null || true

            log "Database ${db_name} setup complete with secure password"
        done
    fi

    success "PostgreSQL databases setup completed"
}

# Generate UUID
generate_uuid() {
    if [ -f /proc/sys/kernel/random/uuid ]; then
        cat /proc/sys/kernel/random/uuid
    else
        python3 -c "import uuid; print(uuid.uuid4())"
    fi
}

# Setup node profiles
# Prompts user to configure node profiles that determine which services run:
# - BLOCKCHAIN_MODE: follower (receives blocks) or hub (produces blocks)
# - MARKET_ROLE: customer (consumes GPU) or shop (provides GPU)
# - HARDWARE_PROFILE: nogpu (no GPU) or gpu (GPU available)
# These profiles are set in ${AITBC_ETC_DIR}/blockchain.env (read by blockchain node)
setup_node_profiles() {
    log "Setting up node profiles..."

    # #871: this step runs before the identities step. If it creates
    # blockchain.env first (by appending the profile keys), step 8 sees an
    # existing file and the open-island template -- gossip, sync and bridge
    # defaults -- is never seeded. Seed it here for follower mode so the
    # profile keys land inside the template. A hub must not inherit follower
    # template keys (websocket gossip, ENABLE_BLOCK_PRODUCTION=false).
    seed_blockchain_template() {
        if [ "${BLOCKCHAIN_MODE:-follower}" != "hub" ] \
            && [ ! -f "${AITBC_ETC_DIR}/blockchain.env" ] \
            && [ -f "${AITBC_ROOT}/examples/blockchain.env.open-island" ]; then
            cp ${AITBC_ROOT}/examples/blockchain.env.open-island ${AITBC_ETC_DIR}/blockchain.env
            log "Seeded ${AITBC_ETC_DIR}/blockchain.env from open-island template"
        fi
    }

    # Skip interactive prompts if blockchain.env already exists or --open-island was used
    if [ "$SKIP_INTERACTIVE" = true ] || [ -f "${AITBC_ETC_DIR}/blockchain.env" ]; then
        log "Skipping interactive prompts (configuration already exists or --open-island mode)"
        if [ -f "${AITBC_ETC_DIR}/blockchain.env" ]; then
            log "Using existing ${AITBC_ETC_DIR}/blockchain.env"
        else
            log "Using default follower configuration for open island"
            BLOCKCHAIN_MODE="follower"
            MARKET_ROLE="customer"
            detect_gpu
            HARDWARE_PROFILE="$DETECTED_HARDWARE"
            if [ "$HARDWARE_PROFILE" = "gpu" ]; then
                log "GPU detected: ${GPU_NAME:-unknown} — setting HARDWARE_PROFILE=gpu"
            fi

            set_env_blockchain() {
                local key="$1"
                local value="$2"

                if grep -q "^${key}=" ${AITBC_ETC_DIR}/blockchain.env; then
                    sed -i "s|^${key}=.*|${key}=${value}|g" ${AITBC_ETC_DIR}/blockchain.env
                else
                    echo "${key}=${value}" >> ${AITBC_ETC_DIR}/blockchain.env
                fi
            }

            seed_blockchain_template
            set_env_blockchain "BLOCKCHAIN_MODE" "$BLOCKCHAIN_MODE"
            set_env_blockchain "MARKET_ROLE" "$MARKET_ROLE"
            set_env_blockchain "HARDWARE_PROFILE" "$HARDWARE_PROFILE"
        fi
        success "Node profiles configured (non-interactive)"
        return 0
    fi

    # Prompt for blockchain mode
    echo ""
    echo "=== Blockchain Mode Selection ==="
    echo "Select the blockchain mode for this node:"
    echo "  1) follower - Receives blocks from hub (default for open island)"
    echo "  2) hub     - Produces and broadcasts blocks"
    read -r -p "Enter choice [1-2] (default: 1): " blockchain_choice
    blockchain_choice=${blockchain_choice:-1}

    case "$blockchain_choice" in
        1)
            BLOCKCHAIN_MODE="follower"
            ;;
        2)
            BLOCKCHAIN_MODE="hub"
            ;;
        *)
            log "Invalid choice, defaulting to follower"
            BLOCKCHAIN_MODE="follower"
            ;;
    esac

    # Prompt for market role
    echo ""
    echo "=== Market Role Selection ==="
    echo "Select the market role for this node:"
    echo "  1) customer - Consumes GPU resources (default)"
    echo "  2) shop     - Provides GPU resources"
    read -r -p "Enter choice [1-2] (default: 1): " market_choice
    market_choice=${market_choice:-1}

    case "$market_choice" in
        1)
            MARKET_ROLE="customer"
            ;;
        2)
            MARKET_ROLE="shop"
            ;;
        *)
            log "Invalid choice, defaulting to customer"
            MARKET_ROLE="customer"
            ;;
    esac

    # Prompt for hardware profile (auto-detect via nvidia-smi)
    detect_gpu
    echo ""
    echo "=== Hardware Profile Selection ==="
    if [ "$DETECTED_HARDWARE" = "gpu" ]; then
        log "GPU detected: ${GPU_NAME:-unknown} (${GPU_COUNT:-1} device(s))"
        echo "Select the hardware profile for this node:"
        echo "  1) nogpu - No GPU available"
        echo "  2) gpu   - GPU available for compute (detected: ${GPU_NAME:-unknown})"
        read -r -p "Enter choice [1-2] (default: 2): " hardware_choice
        hardware_choice=${hardware_choice:-2}
    else
        log "No GPU detected via nvidia-smi"
        echo "Select the hardware profile for this node:"
        echo "  1) nogpu - No GPU available (default)"
        echo "  2) gpu   - GPU available for compute"
        read -r -p "Enter choice [1-2] (default: 1): " hardware_choice
        hardware_choice=${hardware_choice:-1}
    fi

    case "$hardware_choice" in
        1)
            HARDWARE_PROFILE="nogpu"
            ;;
        2)
            HARDWARE_PROFILE="gpu"
            ;;
        *)
            log "Invalid choice, defaulting to ${DETECTED_HARDWARE}"
            HARDWARE_PROFILE="$DETECTED_HARDWARE"
            ;;
    esac

    # Set profiles in blockchain.env
    set_env_blockchain() {
        local key="$1"
        local value="$2"

        if grep -q "^${key}=" ${AITBC_ETC_DIR}/blockchain.env; then
            sed -i "s|^${key}=.*|${key}=${value}|g" ${AITBC_ETC_DIR}/blockchain.env
        else
            echo "${key}=${value}" >> ${AITBC_ETC_DIR}/blockchain.env
        fi
    }

    seed_blockchain_template
    set_env_blockchain "BLOCKCHAIN_MODE" "$BLOCKCHAIN_MODE"
    set_env_blockchain "MARKET_ROLE" "$MARKET_ROLE"
    set_env_blockchain "HARDWARE_PROFILE" "$HARDWARE_PROFILE"

    log "Node profiles configured:"
    log "  BLOCKCHAIN_MODE: $BLOCKCHAIN_MODE"
    log "  MARKET_ROLE: $MARKET_ROLE"
    log "  HARDWARE_PROFILE: $HARDWARE_PROFILE"

    success "Node profiles setup completed"
}

# Setup unique node identities
setup_node_identities() {
    log "Setting up unique node identities..."

    set_env() {
        local key="$1"
        local value="$2"

        if grep -q "^${key}=" ${AITBC_ETC_DIR}/blockchain.env; then
            sed -i "s|^${key}=.*|${key}=${value}|g" ${AITBC_ETC_DIR}/blockchain.env
        else
            echo "${key}=${value}" >> ${AITBC_ETC_DIR}/blockchain.env
        fi
    }

    # Helper for ${AITBC_ETC_DIR}/node.env (mirrors set_env for blockchain.env)
    set_env_node() {
        local key="$1"
        local value="$2"

        if [ ! -f ${AITBC_ETC_DIR}/node.env ]; then
            touch ${AITBC_ETC_DIR}/node.env
        fi

        if grep -q "^${key}=" ${AITBC_ETC_DIR}/node.env 2>/dev/null; then
            sed -i "s|^${key}=.*|${key}=${value}|g" ${AITBC_ETC_DIR}/node.env
        else
            echo "${key}=${value}" >> ${AITBC_ETC_DIR}/node.env
        fi
    }

    # On a re-run -- or any run where blockchain.env already exists -- the
    # profiles step returns early and never sets the BLOCKCHAIN_MODE shell
    # variable, so every ${BLOCKCHAIN_MODE:-follower} below misreads a hub
    # as a follower: it would rewrite GOSSIP_BACKEND to websocket and point
    # GOSSIP_WEBSOCKET_URL/DEFAULT_PEER_RPC_URL at localhost, breaking the
    # node's link to its real hub. Recover the mode from the env file.
    if [ -z "${BLOCKCHAIN_MODE:-}" ] && [ -f ${AITBC_ETC_DIR}/blockchain.env ]; then
        BLOCKCHAIN_MODE=$(sed -n 's/^BLOCKCHAIN_MODE=//p' ${AITBC_ETC_DIR}/blockchain.env | tail -n1 | tr -d '[:space:]')
    fi
    BLOCKCHAIN_MODE="${BLOCKCHAIN_MODE:-follower}"

    # Generate unique IDs. #872: in hub mode PROPOSER_ID must NOT be written
    # here -- init_proposer.py (step 10.5) derives it from the proposer wallet
    # it generates, and a random id in the file makes it refuse to run (an id
    # with no keystore looks like a lost key), so a fresh hub would never get
    # its proposer key.
    PROPOSER_ID="0x$(python3 -c 'import secrets; print(secrets.token_hex(20))')"
    P2P_NODE_ID="node-$(generate_uuid | tr -d '-')"

    # Use pre-configured example if available AND no existing config, otherwise create minimal config
    if [ -f "${AITBC_ETC_DIR}/blockchain.env" ]; then
        # Existing config — preserve it, only add missing IDs
        log "Preserving existing ${AITBC_ETC_DIR}/blockchain.env"
        if ! grep -q "^PROPOSER_ID=" ${AITBC_ETC_DIR}/blockchain.env; then
            if [ "${BLOCKCHAIN_MODE:-follower}" != "hub" ]; then
                set_env PROPOSER_ID "$PROPOSER_ID"
                log "Added unique proposer_id to ${AITBC_ETC_DIR}/blockchain.env"
            else
                log "Hub mode: leaving PROPOSER_ID for init_proposer.py"
            fi
        else
            log "proposer_id already exists in ${AITBC_ETC_DIR}/blockchain.env"
        fi
        # #871: a file created by the profiles step holds only the profile
        # keys -- the identity keys still have to be added.
        if ! grep -q "^P2P_NODE_ID=" ${AITBC_ETC_DIR}/blockchain.env; then
            set_env P2P_NODE_ID "$P2P_NODE_ID"
            log "Added unique p2p_node_id to ${AITBC_ETC_DIR}/blockchain.env"
        fi
    elif [ -f "${AITBC_ROOT}/examples/blockchain.env.open-island" ]; then
        log "Using pre-configured open-island example as base..."
        cp ${AITBC_ROOT}/examples/blockchain.env.open-island ${AITBC_ETC_DIR}/blockchain.env
        # Override with unique IDs
        if [ "${BLOCKCHAIN_MODE:-follower}" != "hub" ]; then
            set_env PROPOSER_ID "$PROPOSER_ID"
        fi
        set_env P2P_NODE_ID "$P2P_NODE_ID"
        log "Configured blockchain.env from open-island example with unique IDs"
    else
        log "Creating minimal blockchain.env with unique IDs..."
        cat > ${AITBC_ETC_DIR}/blockchain.env << EOF
# AITBC Blockchain Configuration (public bootstrap safe)
# Auto-generated unique node identities
P2P_NODE_ID=$P2P_NODE_ID
GOSSIP_BACKEND=broadcast
DEFAULT_PEER_RPC_URL=http://127.0.0.1:8202
BLOCK_SCOPED_PREREGISTERED_TRANSACTIONS=true
SYNC_STATE_ROOT_VALIDATION_ENABLED=true
# Bridge intake: explicit per-lock cap (1,000 AIT). Production refuses
# locks when this is unset or 0 (fail-closed) — keep it set.
BRIDGE_LOCKS_PAUSED=false
BRIDGE_MAX_LOCK_AMOUNT=36000000000
EOF
        if [ "${BLOCKCHAIN_MODE:-follower}" != "hub" ]; then
            set_env PROPOSER_ID "$PROPOSER_ID"
        fi
        log "Created ${AITBC_ETC_DIR}/blockchain.env with unique IDs"
    fi

    # Ensure blockchain gossip defaults exist.
    # Followers use WebSocket gossip back to the hub; the hub still uses redis
    # for the internal gossip broker and exposes WebSocket subscriptions.
    if [ "${BLOCKCHAIN_MODE:-follower}" = "hub" ]; then
        set_env GOSSIP_BACKEND redis
        # Keep the broadcast URL in node.env (not the public blockchain.env)
        # so production nodes can add an authenticated redis:// URL safely.
        set_env_node GOSSIP_BROADCAST_URL redis://localhost:6379
        set_env subscription_enabled true
        set_env subscription_transport websocket
    else
        # Follower: an explicit --open-island re-points gossip at that hub;
        # otherwise preserve an existing GOSSIP_WEBSOCKET_URL — a bare
        # re-run must not reset it to localhost and orphan the node.
        if [ -n "$OPEN_ISLAND_HUB" ]; then
            HUB_WS_URL="$(printf '%s' "$OPEN_ISLAND_HUB" | sed 's|^https://|wss://|; s|^http://|ws://|')/rpc/gossip/ws"
            set_env GOSSIP_WEBSOCKET_URL "$HUB_WS_URL"
        elif ! grep -q "^GOSSIP_WEBSOCKET_URL=" ${AITBC_ETC_DIR}/blockchain.env 2>/dev/null; then
            set_env GOSSIP_WEBSOCKET_URL "ws://127.0.0.1:8202/rpc/gossip/ws"
        fi
        set_env GOSSIP_BACKEND websocket
        set_env subscription_enabled true
        set_env subscription_transport websocket
    fi

    # Set the default peer RPC URL. For a follower joining an open island,
    # this is the hub base URL; for a hub it stays local.
    if [ -n "$OPEN_ISLAND_HUB" ] && [ "${BLOCKCHAIN_MODE:-follower}" != "hub" ]; then
        DEFAULT_PEER_RPC="$OPEN_ISLAND_HUB"
    else
        DEFAULT_PEER_RPC="http://127.0.0.1:8202"
    fi

    # Keep DEFAULT_PEER_RPC_URL in node.env so the public blockchain.env can be
    # downloaded by followers without leaking the local fallback URL.
    # Re-run safety: only (re)write these when the operator passed
    # --open-island/--node-id or the key is absent — a bare re-run must not
    # reset a joined node's hub URL or NODE_ID to localhost/shared defaults.
    # NODE_ID is the hub lease identity (it outranks P2P_NODE_ID), so the
    # generated per-node P2P_NODE_ID is reused when --node-id is not given —
    # the old literal "aitbc" made every follower share one hub lease (#4143).
    if [ -n "$OPEN_ISLAND_HUB" ] && [ "$BLOCKCHAIN_MODE" != "hub" ]; then
        set_env_node "DEFAULT_PEER_RPC_URL" "$OPEN_ISLAND_HUB"
    elif ! grep -q "^DEFAULT_PEER_RPC_URL=" ${AITBC_ETC_DIR}/node.env 2>/dev/null; then
        set_env_node "DEFAULT_PEER_RPC_URL" "$DEFAULT_PEER_RPC"
    fi
    if [ -n "$NODE_ID" ]; then
        set_env_node "NODE_ID" "$NODE_ID"
    elif ! grep -q "^NODE_ID=" ${AITBC_ETC_DIR}/node.env 2>/dev/null; then
        set_env_node "NODE_ID" "$P2P_NODE_ID"
    fi
    if [ -n "$OPEN_ISLAND_HUB" ] && [ "${BLOCKCHAIN_MODE:-follower}" != "hub" ]; then
        set_env_node "ENABLE_BLOCK_PRODUCTION" "false"
        set_env_node "BLOCK_PRODUCTION_CHAINS" ""
        set_env_node "AUTO_SYNC_ENABLED" "true"

        # Boarding an open island: discover the hub proposer and the public
        # blockchain RPC so customer/follower nodes can pay for offers without
        # needing a local proposer wallet.
        log "Fetching hub proposer from $OPEN_ISLAND_HUB/rpc/proposer"
        HUB_PROPOSER_ID=""
        HUB_DISCOVERY_HOST="$(printf '%s' "$OPEN_ISLAND_HUB" | sed 's|^https*://||; s|/.*$||')"
        HUB_BLOCKCHAIN_RPC="${OPEN_ISLAND_HUB%/}/rpc"
        if command -v curl >/dev/null 2>&1; then
            HUB_PROPOSER_RESPONSE=$(curl -sfL --max-time 15 "${OPEN_ISLAND_HUB%/}/rpc/proposer" 2>/dev/null || true)
            if [ -n "$HUB_PROPOSER_RESPONSE" ]; then
                HUB_PROPOSER_ID=$(printf '%s' "$HUB_PROPOSER_RESPONSE" | python3 -c 'import json,sys; print(json.load(sys.stdin).get("proposer_id",""))' 2>/dev/null || true)
            fi
        fi
        if [ -n "$HUB_PROPOSER_ID" ]; then
            set_env_node "HUB_PROPOSER_ID" "$HUB_PROPOSER_ID"
            set_env_node "HUB_DISCOVERY_URL" "$HUB_DISCOVERY_HOST"
            set_env_node "HUB_BLOCKCHAIN_RPC_URL" "$HUB_BLOCKCHAIN_RPC"
            set_env_node "BLOCKCHAIN_RPC_URL" "$HUB_BLOCKCHAIN_RPC"
            success "Hub proposer configured: $HUB_PROPOSER_ID"

            # Fetch the public validator set from network-info so the node
            # has the consensus group and can authenticate gossip peers.
            HUB_VALIDATOR_SET=""
            HUB_NETWORK_INFO=$(curl -sfL --max-time 15 "${OPEN_ISLAND_HUB%/}/rpc/network-info" 2>/dev/null || true)
            if [ -n "$HUB_NETWORK_INFO" ]; then
                HUB_VALIDATOR_SET=$(printf '%s' "$HUB_NETWORK_INFO" | python3 -c 'import json,sys; d=json.load(sys.stdin); print(json.dumps(d.get("validators",[]), separators=(",", ":")))' 2>/dev/null || true)
            fi
            if [ -n "$HUB_VALIDATOR_SET" ]; then
                set_env_node "VALIDATOR_SET" "$HUB_VALIDATOR_SET"
                log "Fetched validator set from hub"
            fi
        else
            warning "Could not fetch hub proposer from $OPEN_ISLAND_HUB/rpc/proposer"
            warning "Customer payments may fail until HUB_PROPOSER_ID is set"
        fi
    fi

    # Use pre-configured node.env example if available AND no existing config
    if [ -f "${AITBC_ETC_DIR}/node.env" ]; then
        # Existing config — preserve it, only add missing p2p_node_id
        log "Preserving existing ${AITBC_ETC_DIR}/node.env"
        if ! grep -q "^P2P_NODE_ID=" ${AITBC_ETC_DIR}/node.env; then
            echo "P2P_NODE_ID=$P2P_NODE_ID" >> ${AITBC_ETC_DIR}/node.env
            log "Added unique p2p_node_id to ${AITBC_ETC_DIR}/node.env"
        else
            log "p2p_node_id already exists in ${AITBC_ETC_DIR}/node.env"
        fi
    elif [ -f "${AITBC_ROOT}/examples/node.env.open-island" ]; then
        log "Using pre-configured open-island node.env example as base..."
        cp ${AITBC_ROOT}/examples/node.env.open-island ${AITBC_ETC_DIR}/node.env
        # Override with unique NODE_ID and p2p_node_id — NODE_ID is the hub
        # lease identity and must differ per node, so reuse P2P_NODE_ID.
        sed -i "s|^NODE_ID=.*|NODE_ID=$P2P_NODE_ID|" ${AITBC_ETC_DIR}/node.env
        sed -i "s|^P2P_NODE_ID=.*|P2P_NODE_ID=$P2P_NODE_ID|" ${AITBC_ETC_DIR}/node.env
        log "Configured node.env from open-island example with unique IDs"
    else
        log "Creating minimal node.env with unique p2p_node_id..."
        cat > ${AITBC_ETC_DIR}/node.env << EOF
# AITBC Node-Specific Environment Configuration
# This file contains variables unique to each node - DO NOT share across nodes

# Node Identity
NODE_ID=$P2P_NODE_ID

# P2P Configuration
# P2P node identity (must be unique for each node)
P2P_NODE_ID=$P2P_NODE_ID

# P2P Peers (comma-separated list of peer nodes)
# Format: hostname:port (e.g., "aitbc1:7070,aitbc2:7070")
p2p_peers=
EOF
        log "Created ${AITBC_ETC_DIR}/node.env with unique p2p_node_id"
    fi

    success "Node identities setup completed"
}

# Ensure new consensus-safety defaults are present in blockchain.env.
# These are added only if the key does not already exist so an operator's
# explicit choice is never overwritten.
ensure_consensus_env_defaults() {
    if [ ! -f "${AITBC_ETC_DIR}/blockchain.env" ]; then
        return
    fi
    if ! grep -q "^BLOCK_SCOPED_PREREGISTERED_TRANSACTIONS=" ${AITBC_ETC_DIR}/blockchain.env; then
        echo "BLOCK_SCOPED_PREREGISTERED_TRANSACTIONS=true" >> ${AITBC_ETC_DIR}/blockchain.env
        log "Added BLOCK_SCOPED_PREREGISTERED_TRANSACTIONS=true to ${AITBC_ETC_DIR}/blockchain.env"
    fi
    if ! grep -q "^SYNC_STATE_ROOT_VALIDATION_ENABLED=" ${AITBC_ETC_DIR}/blockchain.env; then
        echo "SYNC_STATE_ROOT_VALIDATION_ENABLED=true" >> ${AITBC_ETC_DIR}/blockchain.env
        log "Added SYNC_STATE_ROOT_VALIDATION_ENABLED=true to ${AITBC_ETC_DIR}/blockchain.env"
    fi
}

# Setup secure credentials
setup_credentials() {
    log "Setting up secure credentials..."

    # #870: umask 077 is needed while writing secret files below, but it must
    # not leak past this step -- the venv created next would end up 0700 and
    # every service running as aitbc* would fail to read site-packages.
    local _creds_umask
    _creds_umask=$(umask)

    # Generate secure secrets if they don't exist
    if [ ! -f "${AITBC_ETC_DIR}/credentials/api_hash_secret" ]; then
        log "Generating API_KEY_HASH_SECRET..."
        if python3 -c "import secrets; print(secrets.token_hex(32))" > ${AITBC_ETC_DIR}/credentials/api_hash_secret 2>/dev/null; then
            chmod 600 ${AITBC_ETC_DIR}/credentials/api_hash_secret
            log "Generated API_KEY_HASH_SECRET"
        else
            warning "Failed to generate API_KEY_HASH_SECRET"
            warning "Using fallback random value"
            openssl rand -hex 32 > ${AITBC_ETC_DIR}/credentials/api_hash_secret 2>/dev/null || {
                warning "OpenSSL also failed, using timestamp-based fallback"
                echo "$(date +%s)-$(head -c 16 /dev/urandom | xxd -p)" > ${AITBC_ETC_DIR}/credentials/api_hash_secret
            }
            chmod 600 ${AITBC_ETC_DIR}/credentials/api_hash_secret
        fi
    else
        log "API_KEY_HASH_SECRET already exists"
    fi

    if [ ! -f "${AITBC_ETC_DIR}/credentials/keystore_password" ]; then
        log "Generating keystore password..."
        if python3 -c "import secrets; print(secrets.token_hex(32))" > ${AITBC_ETC_DIR}/credentials/keystore_password 2>/dev/null; then
            chmod 600 ${AITBC_ETC_DIR}/credentials/keystore_password
            log "Generated keystore password"
        else
            warning "Failed to generate keystore password"
            warning "Using fallback random value"
            openssl rand -hex 32 > ${AITBC_ETC_DIR}/credentials/keystore_password 2>/dev/null || {
                warning "OpenSSL also failed, using timestamp-based fallback"
                echo "$(date +%s)-$(head -c 16 /dev/urandom | xxd -p)" > ${AITBC_ETC_DIR}/credentials/keystore_password
            }
            chmod 600 ${AITBC_ETC_DIR}/credentials/keystore_password
        fi
    else
        log "Keystore password already exists"
    fi

    # Generate JWT authentication secrets (required for JWT token signing/verification)
    if [ ! -f "${AITBC_ETC_DIR}/credentials/jwt_secret" ]; then
        log "Generating JWT_SECRET..."
        if python3 -c "import secrets; print(secrets.token_hex(32))" > ${AITBC_ETC_DIR}/credentials/jwt_secret 2>/dev/null; then
            chmod 600 ${AITBC_ETC_DIR}/credentials/jwt_secret
            log "Generated JWT_SECRET"
        else
            warning "Failed to generate JWT_SECRET"
            openssl rand -hex 32 > ${AITBC_ETC_DIR}/credentials/jwt_secret 2>/dev/null || {
                warning "OpenSSL also failed, using timestamp-based fallback"
                echo "$(date +%s)-$(head -c 16 /dev/urandom | xxd -p)" > ${AITBC_ETC_DIR}/credentials/jwt_secret
            }
            chmod 600 ${AITBC_ETC_DIR}/credentials/jwt_secret
        fi
    else
        log "JWT_SECRET already exists"
    fi

    if [ ! -f "${AITBC_ETC_DIR}/credentials/secret_key" ]; then
        log "Generating SECRET_KEY..."
        if python3 -c "import secrets; print(secrets.token_hex(32))" > ${AITBC_ETC_DIR}/credentials/secret_key 2>/dev/null; then
            chmod 600 ${AITBC_ETC_DIR}/credentials/secret_key
            log "Generated SECRET_KEY"
        else
            warning "Failed to generate SECRET_KEY"
            openssl rand -hex 32 > ${AITBC_ETC_DIR}/credentials/secret_key 2>/dev/null || {
                warning "OpenSSL also failed, using timestamp-based fallback"
                echo "$(date +%s)-$(head -c 16 /dev/urandom | xxd -p)" > ${AITBC_ETC_DIR}/credentials/secret_key
            }
            chmod 600 ${AITBC_ETC_DIR}/credentials/secret_key
        fi
    else
        log "SECRET_KEY already exists"
    fi

    # Copy proposer_id from blockchain.env to credentials
    if [ -f "${AITBC_ETC_DIR}/blockchain.env" ] && grep -q "^PROPOSER_ID=" ${AITBC_ETC_DIR}/blockchain.env; then
        grep "^PROPOSER_ID=" ${AITBC_ETC_DIR}/blockchain.env | cut -d'=' -f2 > ${AITBC_ETC_DIR}/credentials/proposer_id
        chmod 600 ${AITBC_ETC_DIR}/credentials/proposer_id
        log "Copied proposer_id to credentials"
    else
        log "No proposer_id found in ${AITBC_ETC_DIR}/blockchain.env, generating random ID"
        if python3 -c "import secrets; print(secrets.token_hex(16))" > ${AITBC_ETC_DIR}/credentials/proposer_id 2>/dev/null; then
            chmod 600 ${AITBC_ETC_DIR}/credentials/proposer_id
            log "Generated random proposer_id"
        else
            warning "Failed to generate proposer_id"
            echo "proposer-$(date +%s)-$(head -c 8 /dev/urandom | xxd -p)" > ${AITBC_ETC_DIR}/credentials/proposer_id
            chmod 600 ${AITBC_ETC_DIR}/credentials/proposer_id
            log "Generated fallback proposer_id"
        fi
    fi

    # Create the cluster-wide secrets file. This is loaded by services via
    # EnvironmentFile and must not be served as a public bootstrap file.
    local SECRETS_ENV="${AITBC_ETC_DIR}/blockchain-secrets.env"
    if [ ! -f "$SECRETS_ENV" ]; then
        umask 077
        {
            echo "# AITBC cluster-wide secrets - DO NOT share with followers"
            echo "API_KEY_HASH_SECRET=$(cat ${AITBC_ETC_DIR}/credentials/api_hash_secret)"
            echo "JWT_SECRET=$(cat ${AITBC_ETC_DIR}/credentials/jwt_secret)"
            echo "SECRET_KEY=$(cat ${AITBC_ETC_DIR}/credentials/secret_key)"
        } > "$SECRETS_ENV"
        chown root:aitbc "$SECRETS_ENV"
        chmod 600 "$SECRETS_ENV"
        log "Created $SECRETS_ENV with cluster-wide secrets"
    else
        for pair in "API_KEY_HASH_SECRET:api_hash_secret" "JWT_SECRET:jwt_secret" "SECRET_KEY:secret_key"; do
            local var="${pair%%:*}"
            local cred_file="${AITBC_ETC_DIR}/credentials/${pair##*:}"
            if ! grep -q "^${var}=" "$SECRETS_ENV" && [ -f "$cred_file" ]; then
                echo "${var}=$(cat "$cred_file")" >> "$SECRETS_ENV"
                log "Added $var to $SECRETS_ENV"
            fi
        done
        chmod 600 "$SECRETS_ENV"
    fi

    # Consensus-signing keys are scoped to the blockchain services only
    # (aitbc-blockchain-node, -rpc, -p2p) via validator-secrets.env.
    # Keep them out of the shared secrets file and the public blockchain.env.
    local VALIDATOR_SECRETS_ENV="${AITBC_ETC_DIR}/validator-secrets.env"
    for var in PROPOSER_KEY VALIDATOR_KEYS; do
        for src in ${AITBC_ETC_DIR}/blockchain.env ${AITBC_ETC_DIR}/node.env "$SECRETS_ENV"; do
            [ -f "$src" ] || continue
            if grep -q "^${var}=" "$src"; then
                umask 077
                touch "$VALIDATOR_SECRETS_ENV"
                if ! grep -q "^${var}=" "$VALIDATOR_SECRETS_ENV"; then
                    grep -E "^${var}=" "$src" | head -n1 >> "$VALIDATOR_SECRETS_ENV"
                    log "Moved $var from $src -> $VALIDATOR_SECRETS_ENV"
                fi
                sed -i "/^${var}=/d" "$src"
            fi
        done
    done
    if [ -f "$VALIDATOR_SECRETS_ENV" ]; then
        chown root:root "$VALIDATOR_SECRETS_ENV"
        chmod 600 "$VALIDATOR_SECRETS_ENV"
    fi

    # Remove legacy in-blockchain copy if it exists.
    if [ -f "${AITBC_ETC_DIR}/blockchain.env" ] && grep -q "^API_KEY_HASH_SECRET=" ${AITBC_ETC_DIR}/blockchain.env; then
        sed -i '/^API_KEY_HASH_SECRET=/d' ${AITBC_ETC_DIR}/blockchain.env
        log "Removed API_KEY_HASH_SECRET from blockchain.env"
    fi

    # Write JWT_SECRET and API_KEY_HASH_SECRET to coordinator-api %N.env file
    # systemd %N expands to unit name without .service suffix
    local COORD_ENV="${AITBC_ETC_DIR}/aitbc-coordinator-api.env"
    mkdir -p ${AITBC_ETC_DIR}
    if [ -f "$COORD_ENV" ]; then
        # Update existing values or append
        if grep -q "^JWT_SECRET=" "$COORD_ENV"; then
            sed -i "s|^JWT_SECRET=.*|JWT_SECRET=$(cat ${AITBC_ETC_DIR}/credentials/jwt_secret)|g" "$COORD_ENV"
        else
            echo "JWT_SECRET=$(cat ${AITBC_ETC_DIR}/credentials/jwt_secret)" >> "$COORD_ENV"
        fi
        if grep -q "^API_KEY_HASH_SECRET=" "$COORD_ENV"; then
            sed -i "s|^API_KEY_HASH_SECRET=.*|API_KEY_HASH_SECRET=$(cat ${AITBC_ETC_DIR}/credentials/api_hash_secret)|g" "$COORD_ENV"
        else
            echo "API_KEY_HASH_SECRET=$(cat ${AITBC_ETC_DIR}/credentials/api_hash_secret)" >> "$COORD_ENV"
        fi
    else
        cat > "$COORD_ENV" << EOF
# AITBC Coordinator API service-specific configuration
JWT_SECRET=$(cat ${AITBC_ETC_DIR}/credentials/jwt_secret)
API_KEY_HASH_SECRET=$(cat ${AITBC_ETC_DIR}/credentials/api_hash_secret)
REDIS_URL=redis://localhost:6379/0
EOF
    fi
    # #3190: this file carries JWT_SECRET/API_KEY_HASH_SECRET — owner-only
    # regardless of the ambient umask or a pre-existing 0644 file.
    chmod 600 "$COORD_ENV"
    log "Wrote JWT_SECRET and API_KEY_HASH_SECRET to $COORD_ENV"

    # Create agent-coordinator env file (service references EnvironmentFile without '-' prefix,
    # so a missing file is a hard error on fresh installs). Binds to 127.0.0.1:8107 (v0.5.5 §1).
    # #3078: /api/v1/auth/login 500s without ADMIN_PASSWORD/OPERATOR_PASSWORD/
    # USER_PASSWORD, and no template documented them — generate the three
    # tier passwords into credentials/ (same pattern as jwt_secret) and
    # write them into the env file so a fresh install actually authenticates.
    local AGENT_COORD_ENV="${AITBC_ETC_DIR}/aitbc-agent-coordinator.env"
    if [ ! -f "$AGENT_COORD_ENV" ]; then
        local _agent_pw_err=0
        for _pw_name in agent_admin_password agent_operator_password agent_user_password; do
            if [ ! -f "${AITBC_ETC_DIR}/credentials/${_pw_name}" ]; then
                if python3 -c "import secrets; print(secrets.token_urlsafe(24))" > "${AITBC_ETC_DIR}/credentials/${_pw_name}" 2>/dev/null; then
                    chmod 600 "${AITBC_ETC_DIR}/credentials/${_pw_name}"
                else
                    warning "Failed to generate ${_pw_name}"
                    _agent_pw_err=1
                fi
            fi
        done
        cat > "$AGENT_COORD_ENV" << EOF
# AITBC Agent Coordinator service-specific configuration
AGENT_COORDINATOR_BIND_PORT=8107
AGENT_COORDINATOR_BIND_HOST=127.0.0.1
# /api/v1/auth/login tier passwords (#3078) — generated into
# ${AITBC_ETC_DIR}/credentials/agent_{admin,operator,user}_password;
# rotate by editing both the credential file and this env, then restarting
# aitbc-agent-coordinator.
ADMIN_PASSWORD=$(cat ${AITBC_ETC_DIR}/credentials/agent_admin_password 2>/dev/null)
OPERATOR_PASSWORD=$(cat ${AITBC_ETC_DIR}/credentials/agent_operator_password 2>/dev/null)
USER_PASSWORD=$(cat ${AITBC_ETC_DIR}/credentials/agent_user_password 2>/dev/null)
EOF
        if [ "$_agent_pw_err" -ne 0 ]; then
            warning "Agent-coordinator password generation failed — /api/v1/auth/login will 500 until ADMIN_PASSWORD/OPERATOR_PASSWORD/USER_PASSWORD are set in $AGENT_COORD_ENV"
        fi
        log "Created $AGENT_COORD_ENV"
    else
        log "Preserving existing $AGENT_COORD_ENV"
    fi
    # #3190: tier passwords live in this file — owner-only on create AND on
    # the preserve path (a pre-existing 0644 file must be tightened too).
    chmod 600 "$AGENT_COORD_ENV"

    # Generate runtime secrets file for systemd services
    log "Generating runtime secrets file..."
    if [ -f "${AITBC_ROOT}/scripts/utils/load-keystore-secrets.sh" ]; then
        ${AITBC_ROOT}/scripts/utils/load-keystore-secrets.sh || {
            warning "Failed to generate runtime secrets file"
            warning "Services may fail to start without ${AITBC_RUN_DIR}/secrets/.env"
        }
    else
        warning "load-keystore-secrets.sh not found, skipping runtime secrets generation"
    fi

    # #3464: the agent-coordinator unit loads ONLY $AGENT_COORD_ENV — the
    # shared env files stay off its process so cluster credentials it
    # never uses (faucet/treasury signing material aside, the RPC and
    # coordinator keys it does use must live here). Consolidate every
    # app-read variable that still arrives via the shared files.
    # Precedence mirrors the old unit order (blockchain.env, node.env,
    # blockchain-secrets.env — later files won), so probe secrets first.
    local _agent_coord_keys=(
        REDIS_URL BLOCKCHAIN_RPC_URL BLOCKCHAIN_RPC_API_KEY
        BLOCKCHAIN_RPC_SETTLEMENT_API_KEY COORDINATOR_API_KEY
        FOLLOWER_API_KEY CHAIN_ID
    )
    local _agent_coord_key _shared_env _shared_line
    for _agent_coord_key in "${_agent_coord_keys[@]}"; do
        grep -q "^${_agent_coord_key}=" "$AGENT_COORD_ENV" && continue
        for _shared_env in \
            "${AITBC_ETC_DIR}/blockchain-secrets.env" \
            "${AITBC_ETC_DIR}/node.env" \
            "${AITBC_ETC_DIR}/blockchain.env"; do
            [ -f "$_shared_env" ] || continue
            _shared_line=$(grep "^${_agent_coord_key}=" "$_shared_env" 2>/dev/null | tail -1) || true
            if [ -n "$_shared_line" ]; then
                printf '%s\n' "$_shared_line" >> "$AGENT_COORD_ENV"
                break
            fi
        done
    done
    chmod 600 "$AGENT_COORD_ENV"

    # #4538: the market service's match/hire leg posts task submissions to
    # the agent-coordinator, whose default AGENT_MSG_SIGNATURE_MODE=enforce
    # rejects anonymous callers with 401. The market unit loads only its own
    # env file plus blockchain-secrets.env — neither carries the coordinator
    # credential — so copy COORDINATOR_API_KEY from the agent-coordinator env
    # (already consolidated above, so it is the same key the coordinator
    # accepts) into the market env. AGENT_COORDINATOR_API_KEY wins when an
    # operator has provisioned a dedicated credential instead.
    local MARKET_ENV_FILE="${AITBC_ETC_DIR}/aitbc-market.env"
    if [ -f "$MARKET_ENV_FILE" ]; then
        if ! grep -q "^AGENT_COORDINATOR_API_KEY=" "$MARKET_ENV_FILE" && ! grep -q "^COORDINATOR_API_KEY=" "$MARKET_ENV_FILE"; then
            local _market_coord_line
            _market_coord_line=$(grep "^COORDINATOR_API_KEY=" "$AGENT_COORD_ENV" 2>/dev/null | tail -1) || true
            if [ -n "$_market_coord_line" ]; then
                printf '%s\n' "$_market_coord_line" >> "$MARKET_ENV_FILE"
                chmod 600 "$MARKET_ENV_FILE"
                log "Consolidated COORDINATOR_API_KEY into $MARKET_ENV_FILE (#4538 market→coordinator auth)"
            else
                warning "COORDINATOR_API_KEY not found in $AGENT_COORD_ENV — the market match/hire leg will fail coordinator auth until AGENT_COORDINATOR_API_KEY is set in $MARKET_ENV_FILE (#4538)"
            fi
        fi
    fi

    # #3701: the bridge-monitor unit likewise loads ONLY its own env
    # file — the shared env files carry cluster credentials the monitor
    # never uses. Consolidate the non-secret variables it does read
    # (BLOCKCHAIN_RPC_URL, CHAIN_ID, GENESIS_WALLET_ADDRESS). The legacy
    # GENESIS_WALLET_PRIVATE_KEY payout fallback is deliberately NOT
    # copied: BRIDGE_PAYOUT_PRIVATE_KEY is the supported credential and
    # a fresh install must provision it explicitly.
    # Old unit order was blockchain.env, -blockchain-secrets.env,
    # node.env, aitbc-bridge-monitor.env (later files won), so probe
    # node.env first, then secrets, then the base file.
    local BRIDGE_MON_ENV="${AITBC_ETC_DIR}/aitbc-bridge-monitor.env"
    if [ -f "$BRIDGE_MON_ENV" ]; then
        local _bridge_mon_keys=(BLOCKCHAIN_RPC_URL CHAIN_ID GENESIS_WALLET_ADDRESS)
        local _bridge_mon_key _shared_env _shared_line
        for _bridge_mon_key in "${_bridge_mon_keys[@]}"; do
            grep -q "^${_bridge_mon_key}=" "$BRIDGE_MON_ENV" && continue
            for _shared_env in \
                "${AITBC_ETC_DIR}/node.env" \
                "${AITBC_ETC_DIR}/blockchain-secrets.env" \
                "${AITBC_ETC_DIR}/blockchain.env"; do
                [ -f "$_shared_env" ] || continue
                _shared_line=$(grep "^${_bridge_mon_key}=" "$_shared_env" 2>/dev/null | tail -1) || true
                if [ -n "$_shared_line" ]; then
                    printf '%s\n' "$_shared_line" >> "$BRIDGE_MON_ENV"
                    break
                fi
            done
        done
    fi

    # #4937: one mesh price source — the coordinator /v1/oracle snapshot.
    # Consolidate AITBC_PRICE_ORACLE_URL + AITBC_PRICE_ORACLE_API_KEY into
    # the three bridge-price consumers' unit envs (wallet, exchange,
    # bridge-monitor — each loads ONLY its own env file) so the deposit
    # estimate, sell quote and monitor payout read the same ETH/USD and
    # AIT/USD. Values are probed from the shared env files; the URL falls
    # back to COORDINATOR_API_URL/COORDINATOR_BASE_URL then the coordinator
    # service port, and the API key must be a MINER_API_KEYS entry
    # (AuthLevel.ANY on /v1/oracle/*), extracted from the coordinator env
    # when no explicit AITBC_PRICE_ORACLE_API_KEY is provisioned.
    local _price_unit_envs=(
        "${AITBC_ETC_DIR}/aitbc-wallet.env"
        "${AITBC_ETC_DIR}/aitbc-exchange.env"
        "${AITBC_ETC_DIR}/aitbc-bridge-monitor.env"
    )
    local _price_probe_envs=(
        "${AITBC_ETC_DIR}/aitbc-coordinator-api.env"
        "${AITBC_ETC_DIR}/node.env"
        "${AITBC_ETC_DIR}/blockchain-secrets.env"
        "${AITBC_ETC_DIR}/blockchain.env"
    )
    local _price_url_val="" _price_key_val="" _price_unit_env _shared_env _shared_line
    for _shared_env in "${_price_probe_envs[@]}"; do
        [ -f "$_shared_env" ] || continue
        _shared_line=$(grep "^AITBC_PRICE_ORACLE_URL=" "$_shared_env" 2>/dev/null | tail -1) || true
        if [ -n "$_shared_line" ]; then
            _price_url_val="${_shared_line#*=}"
            break
        fi
    done
    if [ -z "$_price_url_val" ]; then
        for _shared_env in "${_price_probe_envs[@]}"; do
            [ -f "$_shared_env" ] || continue
            _shared_line=$(grep -E "^(COORDINATOR_API_URL|COORDINATOR_BASE_URL)=" "$_shared_env" 2>/dev/null | tail -1) || true
            if [ -n "$_shared_line" ]; then
                _price_url_val="${_shared_line#*=}"
                break
            fi
        done
    fi
    if [ -z "$_price_url_val" ] && [ -f "${_price_probe_envs[0]}" ]; then
        _price_url_val="http://127.0.0.1:8203"
    fi
    for _shared_env in "${_price_probe_envs[@]}"; do
        [ -f "$_shared_env" ] || continue
        _shared_line=$(grep "^AITBC_PRICE_ORACLE_API_KEY=" "$_shared_env" 2>/dev/null | tail -1) || true
        if [ -n "$_shared_line" ]; then
            _price_key_val="${_shared_line#*=}"
            break
        fi
    done
    if [ -z "$_price_key_val" ] && [ -f "${_price_probe_envs[0]}" ]; then
        _shared_line=$(grep "^MINER_API_KEYS=" "${_price_probe_envs[0]}" 2>/dev/null | tail -1) || true
        if [ -n "$_shared_line" ]; then
            _price_key_val=$(printf '%s' "${_shared_line#*=}" | tr -d '[:space:][]"'"'"'' | cut -d, -f1)
        fi
    fi
    for _price_unit_env in "${_price_unit_envs[@]}"; do
        [ -f "$_price_unit_env" ] || continue
        local _price_wrote=0
        if [ -n "$_price_url_val" ] && ! grep -q "^AITBC_PRICE_ORACLE_URL=" "$_price_unit_env"; then
            printf 'AITBC_PRICE_ORACLE_URL=%s\n' "$_price_url_val" >> "$_price_unit_env"
            _price_wrote=1
        fi
        if [ -n "$_price_key_val" ] && ! grep -q "^AITBC_PRICE_ORACLE_API_KEY=" "$_price_unit_env"; then
            printf 'AITBC_PRICE_ORACLE_API_KEY=%s\n' "$_price_key_val" >> "$_price_unit_env"
            _price_wrote=1
        fi
        if [ "$_price_wrote" = "1" ]; then
            chmod 600 "$_price_unit_env"
            log "Consolidated mesh price oracle settings into $_price_unit_env (#4937)"
        fi
    done

    # #4439: the event-bridge unit no longer loads blockchain-secrets.env —
    # its gossip settings arrive via the per-unit %N.env file. Consolidate
    # GOSSIP_BROADCAST_URL (the only var it needs beyond the shared
    # non-secret files) so a fresh hub install keeps working. Old unit
    # order was blockchain.env, node.env, -blockchain-secrets.env (later
    # files won), so probe secrets first, then node.env, then the base.
    local EB_ENV="${AITBC_ETC_DIR}/aitbc-blockchain-event-bridge.env"
    if ! grep -q "^GOSSIP_BROADCAST_URL=" "$EB_ENV" 2>/dev/null; then
        local _eb_line
        for _shared_env in \
            "${AITBC_ETC_DIR}/blockchain-secrets.env" \
            "${AITBC_ETC_DIR}/node.env" \
            "${AITBC_ETC_DIR}/blockchain.env"; do
            [ -f "$_shared_env" ] || continue
            _eb_line=$(grep "^GOSSIP_BROADCAST_URL=" "$_shared_env" 2>/dev/null | tail -1) || true
            if [ -n "$_eb_line" ]; then
                [ -f "$EB_ENV" ] || { touch "$EB_ENV"; chmod 600 "$EB_ENV"; }
                printf '%s\n' "$_eb_line" >> "$EB_ENV"
                break
            fi
        done
    fi

    # Restore the caller's umask so secret-write scoping cannot leak into
    # later steps (venv creation, package installs, env files).
    umask "$_creds_umask"

    success "Secure credentials setup completed"
}

# Generate or verify the hub proposer wallet
setup_proposer_wallet() {
    if [ "${BLOCKCHAIN_MODE:-follower}" != "hub" ]; then
        return 0
    fi
    if [ ! -f "${AITBC_ROOT}/venv/bin/python" ]; then
        warning "Virtual environment not found, cannot generate proposer wallet"
        return 0
    fi
    log "Setting up hub proposer wallet..."
    if PYTHONPATH=${AITBC_ROOT} ${AITBC_ROOT}/venv/bin/python ${AITBC_ROOT}/scripts/deployment/init_proposer.py; then
        success "Proposer wallet configured"
    else
        warning "Proposer wallet setup failed — check ${AITBC_ROOT}/scripts/deployment/init_proposer.py"
    fi
}


# Setup Python virtual environments
setup_venvs() {
    log "Setting up Python virtual environments..."

    # Create central virtual environment if it doesn't exist
    if [ ! -d "${AITBC_ROOT}/venv" ]; then
        log "Creating central virtual environment..."
        cd "${AITBC_ROOT}"
        if ! python3 -m venv venv; then
            warning "Failed to create virtual environment"
            warning "Checking if configs exist that might need cleanup..."

            # Check for existing configs that might have been created before venv failure
            if [ -d "${AITBC_ETC_DIR}" ] && [ "$(ls -A ${AITBC_ETC_DIR} 2>/dev/null)" ]; then
                warning "Found existing configs in ${AITBC_ETC_DIR}"
                warning "Virtual environment creation failed, but configs exist"
                warning "You may need to manually create the venv or remove configs and retry"
                warning "Manual venv creation: cd ${AITBC_ROOT} && python3 -m venv venv"
                # Don't fail the entire setup, just warn
                return 0
            else
                error "Failed to create virtual environment and no existing configs found"
                error "Please ensure python3-venv is installed: apt install python3-venv"
            fi
        fi

        # Activate venv with error handling
        # shellcheck disable=SC1091
        if ! source venv/bin/activate; then
            warning "Failed to activate virtual environment"
            warning "Virtual environment may be corrupted"
            warning "Manual fix: rm -rf ${AITBC_ROOT}/venv && python3 -m venv ${AITBC_ROOT}/venv"
            return 0
        fi

        # Upgrade pip with error handling
        if ! pip install --upgrade pip; then
            warning "Failed to upgrade pip in virtual environment"
            warning "Continuing with existing pip version"
        fi
    else
        log "Central virtual environment already exists, activating..."
        # shellcheck disable=SC1091
        if ! source "${AITBC_ROOT}/venv/bin/activate"; then
            warning "Failed to activate existing virtual environment"
            warning "Virtual environment may be corrupted"
            warning "Manual fix: rm -rf ${AITBC_ROOT}/venv && python3 -m venv ${AITBC_ROOT}/venv"
            return 0
        fi
    fi

    # Install dependencies using install-profiles.sh
    log "Installing dependencies using install-profiles.sh..."

    # Detect appropriate profile based on configuration
    local PROFILE="server-no-gpu"  # default

    # Check if install-profiles.sh exists
    if [ -f "${AITBC_ROOT}/scripts/deployment/install-profiles.sh" ]; then
        log "Using install-profiles.sh for dependency installation..."

        # Try to detect profile from environment if available
        # Maps role axes to valid install-profiles.sh profile names:
        #   provider-gpu    — any node with GPU (gets ai-ml.txt with pycuda, torch, etc.)
        #   hub             — hub node without GPU
        #   customer-no-gpu — follower + customer, no GPU (lightweight CLI + wallet)
        #   server-no-gpu   — follower + shop, no GPU (core blockchain services)
        if [ -f "${AITBC_ETC_DIR}/blockchain.env" ]; then
            # #2787: systemd-env parse, not source (see get_node_role above).
            local _env_reader="${AITBC_ROOT}/scripts/utils/systemd-env.sh"
            local _hw _bm _mr
            _hw=$("$_env_reader" get "${AITBC_ETC_DIR}/blockchain.env" HARDWARE_PROFILE 2>/dev/null || true)
            _bm=$("$_env_reader" get "${AITBC_ETC_DIR}/blockchain.env" BLOCKCHAIN_MODE 2>/dev/null || true)
            _mr=$("$_env_reader" get "${AITBC_ETC_DIR}/blockchain.env" MARKET_ROLE 2>/dev/null || true)
            if [ "$_hw" = "gpu" ]; then
                PROFILE="provider-gpu"
            elif [ "$_bm" = "hub" ]; then
                PROFILE="hub"
            elif [ "$_mr" = "customer" ]; then
                PROFILE="customer-no-gpu"
            else
                PROFILE="server-no-gpu"
            fi
        fi

        log "Installing profile: $PROFILE"
        ${AITBC_ROOT}/scripts/deployment/install-profiles.sh "$PROFILE" || warning "Failed to install profile $PROFILE"
    else
        log "install-profiles.sh not found, using manual installation..."

        # Fallback to manual installation
        if [ -f "${AITBC_ROOT}/requirements.txt" ]; then
            log "Installing core production dependencies..."
            pip install -r ${AITBC_ROOT}/requirements.txt || warning "Failed to install core dependencies"
        else
            warning "requirements.txt not found — refusing unpinned installs (#838); aborting install"
            exit 1
        fi

        # Dependency tiers -- mirrors install-profiles.sh. The test tier goes on
        # every node (pyproject's addopts hard-require pytest-rerunfailures, so
        # without it pytest cannot even collect); the dev tier goes only on the
        # designated dev node.
        if [ -f "${AITBC_ROOT}/requirements-test.txt" ]; then
            log "Installing test tier..."
            # requirements-dev.txt is not constraint-legal as-is (it carries
            # extras); dev-constraints.sh strips them.
            TEST_CONSTRAINTS="$(mktemp)"
            ${AITBC_ROOT}/scripts/utils/dev-constraints.sh > "$TEST_CONSTRAINTS" \
                || error "Failed to build test constraints"
            pip install -r ${AITBC_ROOT}/requirements-test.txt -c "$TEST_CONSTRAINTS" \
                || error "Failed to install test dependencies"
            rm -f "$TEST_CONSTRAINTS"
        fi

        if [ "${AITBC_DEV_NODE:-0}" = "1" ] || [ -f ${AITBC_ETC_DIR}/dev-node ]; then
            if [ -f "${AITBC_ROOT}/requirements-dev.txt" ]; then
                log "Dev node: installing dev tier..."
                pip install -r ${AITBC_ROOT}/requirements-dev.txt \
                    || error "Failed to install dev dependencies"
            fi
        else
            log "Not a dev node: skipping dev tier."
        fi
    fi

    # Install repo-local packages (aitbc-shared, aitbc-crypto, aitbc-errors,
    # aitbc-sdk, ...). The CLI and services import these as top-level packages,
    # and aitbc/exceptions.py itself re-exports from aitbc_errors -- so a venv
    # without them does not fail here, it fails on first request.
    #
    # This used to be an inline per-package loop with `>/dev/null 2>&1` and a
    # warning on failure. Two problems: it hid the reason for a failure, and
    # installing one package at a time only resolved because the unpublished
    # siblings happened to sort alphabetically before their dependants.
    # install-path-packages.sh installs them in one pip invocation and fails
    # loudly. Keep it fatal: continuing past this produces a node that looks
    # installed and is not.
    log "Installing repo-local packages..."
    if ! ${AITBC_ROOT}/scripts/utils/install-path-packages.sh ${AITBC_ROOT}/venv; then
        error "Failed to install repo-local path packages"
    fi

    # Install AITBC CLI
    log "Installing AITBC CLI..."
    if [ -d "${AITBC_ROOT}/cli" ]; then
        cd "${AITBC_ROOT}/cli"
        pip install -e . || warning "Failed to install AITBC CLI"
        log "AITBC CLI installed"
    else
        warning "CLI directory not found at ${AITBC_ROOT}/cli"
    fi

    # #870: verify the thing that used to break, rather than trusting the
    # umask bookkeeping above -- a 077 leak left the venv 0700 and every
    # aitbc* service failed on import.
    if [ -x ${AITBC_ROOT}/venv/bin/python ]; then
        if ! sudo -u aitbc test -r ${AITBC_ROOT}/venv/bin/python \
            || ! sudo -u aitbc ${AITBC_ROOT}/venv/bin/python -c "import sys; sys.exit(0)" 2>/dev/null; then
            warning "${AITBC_ROOT}/venv is not readable by the aitbc service user (umask leak?)."
            warning "Services run as aitbc-* users and cannot start from an unreadable venv."
            error "Fix: chmod -R a+rX ${AITBC_ROOT}/venv"
        fi
        log "Verified ${AITBC_ROOT}/venv is readable by the aitbc user"
    fi

    success "Virtual environments setup completed"
}

# Ensure every linked aitbc-* unit has a matching ${AITBC_ETC_DIR}/%N.env file.
# systemd EnvironmentFile=${AITBC_ETC_DIR}/%N.env fails hard when the file is absent.
ensure_service_env_files() {
    log "Ensuring per-service environment files exist..."
    mkdir -p ${AITBC_ETC_DIR}
    # Env files can carry secrets (API keys, DB passwords), so stubs are
    # created owner-only (0600), never 0644 — the same rule update.sh's
    # ensure_env_files enforces (#1719; the 0644 stubs this function used to
    # create are the #1730 finding). Owner follows the unit's User= so a
    # service reading its env file directly keeps access; systemd itself
    # parses EnvironmentFile= as root either way.
    local unit base env_file svc_user
    for unit in ${AITBC_SYSTEMD_DIR}/aitbc-*.service ${AITBC_SYSTEMD_DIR}/aitbc-*.timer; do
        [ -e "$unit" ] || continue
        base=$(basename "$unit")
        base="${base%.service}"
        base="${base%.timer}"
        env_file="${AITBC_ETC_DIR}/${base}.env"
        if [ ! -f "$env_file" ]; then
            svc_user=$(sed -n 's/^User=//p' "$unit" | head -1 | tr -d '"')
            case "$svc_user" in
                "" | *[!a-zA-Z0-9_-]*) svc_user=root ;;
            esac
            if ! id "$svc_user" >/dev/null 2>&1; then
                svc_user=root
            fi
            if install -o "$svc_user" -m 0600 /dev/null "$env_file" 2>/dev/null; then
                log "Created missing env file: $env_file ($svc_user 0600)"
            else
                # Non-root context (tests): owner stays the caller, still 0600.
                touch "$env_file"
                chmod 600 "$env_file"
                log "Created missing env file: $env_file (0600)"
            fi
        else
            # Pre-existing env files: drop other-class access; owner/group
            # perms are preserved so legitimate readers are unaffected.
            chmod o-rwx "$env_file" 2>/dev/null || true
        fi
    done

    # Common shared env files referenced by many services. Create empty ones
    # if they do not exist; service files now use the '-' prefix so missing
    # files do not cause resource failures, but we still want them present.
    for common in ${AITBC_ETC_DIR}/node.env ${AITBC_ETC_DIR}/blockchain.env; do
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

    # #3190: the unit loop above only covers env files of LINKED units —
    # on follower/customer roles the coordinator-api/exchange/wallet/p2p
    # env files written by setup_postgresql_databases.sh (DATABASE_URL DB
    # passwords) and the JWT_SECRET appended by setup_credentials have no
    # linked unit and stayed 0644 world-readable. Sweep EVERY
    # ${AITBC_ETC_DIR}/*.env so no env file keeps other-class access.
    # bootstrap.env is the documented exception: it is the PUBLIC follower
    # bootstrap rendered by scripts/genesis/render-bootstrap-env.sh and served
    # at /agent/bootstrap.env — it must stay world-readable.
    local env_f
    for env_f in "${AITBC_ETC_DIR}"/*.env; do
        [ -e "$env_f" ] || continue
        [ "$(basename "$env_f")" = "bootstrap.env" ] && continue
        chmod o-rwx "$env_f" 2>/dev/null || true
    done

    success "Per-service environment files verified"
}

# #3917: the stock tmp.mount sizes /tmp tmpfs at 50% of *host-visible*
# RAM. On nodes whose RAM is smaller than the host's (containers) that
# ceiling can exceed the node's own memory — a 24G node ran with a 31.4G
# /tmp cap and no swap, so stale scratch OOM-killed the box. tmpfs pages
# are unevictable, so the ceiling must stay well under RAM. Drop in a
# cap of half of MemTotal, clamped to [1G, 8G]. The drop-in repeats the
# stock Options= line in full: .mount Options= does not reliably merge
# partial overrides, and a complete line is correct under either
# semantic; the later size= wins over the unit's size=50% when merged.
setup_tmp_mount_cap() {
    [ -f "$AITBC_MEMINFO" ] || return 0
    local kb cap_gib
    kb=$(awk '/^MemTotal:/ {print $2}' "$AITBC_MEMINFO" 2>/dev/null) || true
    [ -n "$kb" ] || { warning "cannot read MemTotal — leaving tmp.mount stock size"; return 0; }
    cap_gib=$(( kb / 1024 / 1024 / 2 ))
    [ "$cap_gib" -lt 1 ] && cap_gib=1
    [ "$cap_gib" -gt 8 ] && cap_gib=8
    local dropin_dir="${AITBC_SYSTEMD_DIR}/tmp.mount.d"
    mkdir -p "$dropin_dir"
    printf '[Mount]\nOptions=mode=1777,strictatime,nosuid,nodev,size=%sG,nr_inodes=1m\n' \
        "$cap_gib" > "${dropin_dir}/50-aitbc-tmp-size.conf"
    if command -v systemctl >/dev/null 2>&1; then
        systemctl daemon-reload || warning "daemon-reload failed — tmp.mount cap applies at next boot"
    fi
    log "tmp.mount /tmp tmpfs capped at ${cap_gib}G (half of MemTotal, clamped 1-8G)"
}

# #3956/#3957: systemd-tmpfiles ages /tmp contents by birth time and has no
# built-in protection for systemd-private-* namespace templates. A unit
# running longer than the aging window (vendor default 10d) loses its
# template in the daily cleanup, and every subsequent `systemctl reload`
# of it fails with ENOENT namespace errors — the reload re-entry needs the
# template created at unit start. node2 hit this live at 2d under a manual
# aging override; the vendor rule endangers every node at 10d. Ship the
# exclusion on every node so a rebuild cannot silently reopen the rot.
setup_tmpfiles_private_exclusion() {
    mkdir -p "$AITBC_TMPFILES_DIR"
    cat > "${AITBC_TMPFILES_DIR}/aitbc-protect-systemd-private.conf" <<'EOF'
# Protect systemd PrivateTmp template dirs from tmpfiles aging cleanup (#3956).
#
# /tmp/systemd-private-<bootid>-<unit>-<suffix>/ is the namespace template
# systemd needs when re-entering a running unit's mount namespace (systemctl
# reload re-execution). systemd-tmpfiles ages /tmp contents by birth time and
# has NO built-in protection for these dirs (verified on systemd 257.13): any
# service running longer than the aging window (vendor default 10d; node2's
# aitbc-tmp.conf override 2d) silently loses its template in the daily
# cleanup, and every reload of it fails with ENOENT namespace errors until
# the skeleton is recreated or the unit restarts.
X /tmp/systemd-private-*
EOF
    log "tmpfiles exclusion for systemd-private templates installed"
}

# Install systemd services
install_services() {
    log "Installing systemd services..."

    setup_tmp_mount_cap
    setup_tmpfiles_private_exclusion

    # Use link-systemd.sh script for consistent service linking
    if [ -f "${AITBC_ROOT}/scripts/utils/link-systemd.sh" ]; then
        log "Using link-systemd.sh to install services..."
        ${AITBC_ROOT}/scripts/utils/link-systemd.sh
    else
        warning "link-systemd.sh not found, using manual installation..."
        # Install services based on node role
        local role
        role=$(get_node_role)
        local role_services
        read -ra role_services <<< "$(get_services_for_role "$role")"
        log "Installing ${#role_services[@]} services for role '$role'..."

        for svc_base in "${role_services[@]}"; do
            # Handle both .service and .timer units
            if [[ "$svc_base" == *.timer ]]; then
                local unit="${svc_base}"
            else
                local unit="${svc_base}.service"
            fi
            # Find unit file in app directories
            svc_file=$(find ${AITBC_ROOT}/apps ${AITBC_ROOT}/scripts -name "$unit" -print -quit 2>/dev/null)
            if [ -n "$svc_file" ]; then
                log "Installing $unit..."
                ln -sf "$svc_file" ${AITBC_SYSTEMD_DIR}/
            else
                warning "Unit file not found: $unit"
            fi
        done

        # Reload systemd
        systemctl daemon-reload
    fi

    # Add aitbc CLI to system PATH
    log "Adding aitbc CLI to system PATH..."
    # Create wrapper script in ${AITBC_BIN_DIR}/aitbc.
    # Sourcing the venv keeps PYTHONPATH and editable package metadata
    # consistent with the way the repo is developed.
    cat > "${AITBC_BIN_DIR}/aitbc" << EOF
#!/bin/sh
set -e
. "${AITBC_ROOT}/venv/bin/activate"
exec "${AITBC_ROOT}/venv/bin/python" -m aitbc_cli.core.main "\$@"
EOF
    chmod +x "${AITBC_BIN_DIR}/aitbc"
    log "aitbc CLI installed to ${AITBC_BIN_DIR}/aitbc"

    ensure_service_env_files

    success "Systemd services installed"
}

# Setup backup service
setup_backup() {
    log "Setting up backup service..."

    local backup_script="${AITBC_ROOT}/scripts/maintenance/aitbc-backup.sh"
    local backup_service="${AITBC_ROOT}/scripts/maintenance/aitbc-backup.service"
    local backup_timer="${AITBC_ROOT}/scripts/maintenance/aitbc-backup.timer"

    if [ ! -f "$backup_script" ]; then
        warning "Backup script not found: $backup_script"
        return 0
    fi

    # Make script executable
    chmod +x "$backup_script"

    # Create backup directory
    mkdir -p /var/backups/aitbc

    # Link service and timer files if they exist
    if [ -f "$backup_service" ]; then
        ln -sf "$backup_service" ${AITBC_SYSTEMD_DIR}/
    else
        warning "Backup service file not found: $backup_service"
    fi

    if [ -f "$backup_timer" ]; then
        ln -sf "$backup_timer" ${AITBC_SYSTEMD_DIR}/
    else
        warning "Backup timer file not found: $backup_timer"
    fi

    systemctl daemon-reload

    # Enable and start the timer
    # shellcheck disable=SC2015
    systemctl enable aitbc-backup.timer 2>/dev/null && log "  Backup timer enabled" || warning "  Could not enable backup timer"
    # shellcheck disable=SC2015
    systemctl start aitbc-backup.timer 2>/dev/null && log "  Backup timer started" || warning "  Could not start backup timer"

    success "Backup service configured (daily at 01:00, 30-day retention)"
}

prepare_health_check() {
    log "Preparing health check script..."

    if [ ! -f "$HEALTH_CHECK_SCRIPT" ]; then
        error "Health check script not found: $HEALTH_CHECK_SCRIPT"
    fi

    chmod +x "$HEALTH_CHECK_SCRIPT"
    ln -sf "$HEALTH_CHECK_SCRIPT" "$LEGACY_HEALTH_CHECK_PATH"

    success "Health check script ready"
}

# Start services
start_services() {
    log "Starting AITBC services..."

    local role
    role=$(get_node_role)
    log "Node role: $role"

    # Get services for this role
    local services
    read -ra services <<< "$(get_services_for_role "$role")"
    log "Starting ${#services[@]} services for role '$role'..."

    local failed=()
    for svc in "${services[@]}"; do
        if systemctl start "$svc" 2>/dev/null; then
            log "  Started: $svc"
        else
            warning "  Failed to start: $svc"
            failed+=("$svc")
        fi
    done

    # Wait for services to initialize
    sleep 10

    # Report status
    local active_count=0
    for svc in "${services[@]}"; do
        if systemctl is-active --quiet "$svc" 2>/dev/null; then
            active_count=$((active_count + 1))
        fi
    done
    log "Services active: ${active_count}/${#services[@]}"

    if [ "${#failed[@]}" -gt 0 ]; then
        warning "Failed services: ${failed[*]}"
        warning "Check logs: journalctl -u <service-name> -f"
    fi

    # Run health check (timeout-bounded: a stalled probe must not hang setup)
    timeout 600 "$HEALTH_CHECK_SCRIPT" || warning "Health check reported issues"
}

# Setup auto-start
setup_autostart() {
    log "Setting up auto-start..."

    local role
    role=$(get_node_role)
    log "Node role: $role"

    local services
    read -ra services <<< "$(get_services_for_role "$role")"
    log "Enabling ${#services[@]} services for role '$role'..."

    for svc in "${services[@]}"; do
        # shellcheck disable=SC2015
        systemctl enable "$svc" 2>/dev/null && log "  Enabled: $svc" || warning "  Could not enable: $svc"
    done

    success "Auto-start configured"
}

# Main function
main() {
    echo "=== AITBC SETUP STARTED ==="
    log "Starting AITBC setup..."

    if [ "$SETUP_DRY_RUN" = true ] || [ "${AITBC_SETUP_DRY_RUN:-}" = "1" ]; then
        log "Dry run: would use AITBC_ROOT=${AITBC_ROOT}"
        log "  AITBC_ETC_DIR=${AITBC_ETC_DIR}"
        log "  AITBC_DATA_DIR=${AITBC_DATA_DIR}"
        log "  AITBC_LOG_DIR=${AITBC_LOG_DIR}"
        log "  AITBC_RUN_DIR=${AITBC_RUN_DIR}"
        log "  AITBC_SYSTEMD_DIR=${AITBC_SYSTEMD_DIR}"
        log "  AITBC_BIN_DIR=${AITBC_BIN_DIR}"
        log "  FORCE_SETUP=${FORCE_SETUP}"
        success "Dry run complete (no changes made)"
        exit 0
    fi

    # If already installed, forward to update.sh unless --force was given.
    # Signals of an existing install: ${AITBC_ETC_DIR}/node.env + ${AITBC_ROOT}/venv
    if [ "$FORCE_SETUP" = "false" ] \
       && [ -f ${AITBC_ETC_DIR}/node.env ] \
       && [ -d ${AITBC_ROOT}/venv ]; then
        local update_script="${AITBC_ROOT}/scripts/deployment/update.sh"
        warning "AITBC is already installed on this node (${AITBC_ETC_DIR}/node.env + ${AITBC_ROOT}/venv exist)"
        if [ -x "$update_script" ]; then
            log "Forwarding to update.sh (use --force to re-run full setup)..."
            exec "$update_script"
        else
            warning "update.sh not found at $update_script — continuing with full setup"
        fi
    fi

    echo "[STEP 1/12] Checking root privileges..."
    check_root
    echo "[STEP 1/12] ✓ Root privileges verified"

    echo "[STEP 2/12] Checking prerequisites..."
    check_prerequisites
    echo "[STEP 2/12] ✓ Prerequisites check passed"

    echo "[STEP 3/12] Cloning repository..."
    clone_repo
    echo "[STEP 3/12] ✓ Repository cloned"

    echo "[STEP 4/12] Setting up runtime directories..."
    setup_runtime_directories
    echo "[STEP 4/12] ✓ Runtime directories created"

    echo "[STEP 5/12] Setting up service users..."
    setup_service_users
    echo "[STEP 5/12] ✓ Service users created"

    echo "[STEP 6/12] Setting up PostgreSQL databases..."
    setup_postgresql_databases
    echo "[STEP 6/12] ✓ PostgreSQL databases configured"

    echo "[STEP 7/12] Setting up node profiles..."
    setup_node_profiles
    ensure_consensus_env_defaults
    echo "[STEP 7/12] ✓ Node profiles configured"

    echo "[STEP 8/12] Setting up node identities..."
    setup_node_identities
    echo "[STEP 8/12] ✓ Node identities configured"

    echo "[STEP 9/12] Setting up credentials..."
    setup_credentials
    echo "[STEP 9/12] ✓ Credentials configured"

    echo "[STEP 10/12] Setting up virtual environments..."
    setup_venvs
    echo "[STEP 10/12] ✓ Virtual environments created"

    echo "[STEP 10.5/12] Setting up hub proposer wallet (if hub)..."
    setup_proposer_wallet
    echo "[STEP 10.5/12] ✓ Proposer wallet configured"

    echo "[STEP 11/12] Installing systemd services..."
    install_services
    echo "[STEP 11/12] ✓ Systemd services installed"

    echo "[STEP 12/12] Setting up backup service..."
    setup_backup
    echo "[STEP 12/12] ✓ Backup service configured"

    echo "[PREPARING] Preparing health check..."
    echo "[VALIDATING] Validating hub connection..."
    validate_hub_connection
    echo "[VALIDATING] ✓ Hub connection validated"
    prepare_health_check
    echo "[PREPARING] ✓ Health check prepared"

    echo "[STARTING] Starting AITBC services..."
    start_services
    echo "[STARTING] ✓ Services started"

    echo "[AUTOSTART] Configuring auto-start..."
    setup_autostart
    echo "[AUTOSTART] ✓ Auto-start configured"

    success "AITBC setup completed!"
    echo "=== AITBC SETUP COMPLETED ==="
    echo ""
    echo "Service Information:"
    echo "  Wallet API: http://localhost:8108/health"
    echo "  Exchange API: http://localhost:8106/api/health"
    echo "  Coordinator API: http://localhost:8203/health"
    echo "  API Gateway: http://localhost:8201/health"
    echo "  Blockchain RPC: http://localhost:8202/health"
    echo "  Event Bridge: http://localhost:8205/health"
    echo ""
    echo "Runtime Directories:"
    echo "  Keystore: ${AITBC_DATA_DIR}/keystore/"
    echo "  Data: ${AITBC_DATA_DIR}/data/"
    echo "  Logs: ${AITBC_LOG_DIR}/"
    echo "  Config: ${AITBC_ETC_DIR}/"
    echo "  Credentials: ${AITBC_ETC_DIR}/credentials/ (600 permissions)"
    echo "  Runtime secrets: ${AITBC_RUN_DIR}/secrets/ (tmpfs)"
    echo "  Backups: /var/backups/aitbc/ (30-day retention)"
    echo ""
    echo "Management Commands:"
    echo "  Health check: $HEALTH_CHECK_SCRIPT"
    echo "  Load secrets: ${AITBC_ROOT}/scripts/utils/load-keystore-secrets.sh"
    echo "  Restart services: systemctl restart aitbc-wallet aitbc-coordinator-api aitbc-exchange"
    echo "  View logs: journalctl -u aitbc-wallet -f"
    echo "  Manual backup: ${AITBC_ROOT}/scripts/maintenance/aitbc-backup.sh"
    echo "  Backup timer: systemctl status aitbc-backup.timer"
    echo ""
    echo "Security Notes:"
    echo "  - Secrets stored in ${AITBC_ETC_DIR}/credentials/ with 600 permissions"
    echo "  - Services load secrets at runtime via systemd ExecStartPre"
    echo "  - API_KEY_HASH_SECRET required (no insecure default)"
    echo "  - Per-service env files in ${AITBC_ETC_DIR}/<service-name>.env (systemd %N.env)"
    echo "  - DATABASE_URL includes credentials (generated by setup_postgresql_databases.sh)"
    echo ""

    # ── Nginx config hint ──────────────────────────────────────
    # The container can install its own nginx config, but the host reverse
    # proxy must be installed on the HOST machine (outside the container).
    # Hint the sysadmin to the right config pair based on node role.
    local _role _container_conf _host_conf
    _role=$(get_node_role)
    _container_conf="nginx-aitbc.conf.example"
    case "$_role" in
        hub)
            _host_conf="nginx-hub-proxy.conf.example"
            ;;
        shop)
            _host_conf="nginx-shop-proxy.conf.example"
            ;;
        *)
            _host_conf="nginx-customer-proxy.conf.example"
            ;;
    esac

    echo "Nginx Configuration (next steps):"
    echo "  Container config (install inside this container):"
    echo "    cp ${AITBC_ROOT}/examples/nginx/$_container_conf /etc/nginx/sites-available/aitbc"
    echo "    ln -sf /etc/nginx/sites-available/aitbc /etc/nginx/sites-enabled/aitbc"
    echo "    # Edit: set_real_ip_from <edge bridge IPs> — see the header comment"
    echo ""
    echo "  Host reverse proxy (install on the HOST machine, NOT in this container):"
    echo "    # From the host, copy from the container or repo:"
    echo "    cp ${AITBC_ROOT}/examples/nginx/$_host_conf /etc/nginx/sites-available/aitbc-proxy"
    echo "    ln -sf /etc/nginx/sites-available/aitbc-proxy /etc/nginx/sites-enabled/aitbc-proxy"
    echo "    # Edit: replace YOUR_DOMAIN and CONTAINER_IP"
    echo "    # This edge proxy terminates TLS — install certs with:"
    echo "    #   certbot --nginx -d YOUR_DOMAIN"
    echo ""
    echo "  See: ${AITBC_ROOT}/examples/nginx/README.md for full instructions"

    agent_print_followup
}

# Run main function — only when executed, never when sourced (same guard
# as update.sh, so tests can source individual functions).
if [[ "${BASH_SOURCE[0]:-$0}" == "${0}" ]]; then
    main "$@"
fi
