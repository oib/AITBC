#!/bin/bash

# AITBC Service Health Check Script
# Comprehensive health monitoring for AITBC services
# Checks service health endpoints, resource usage, and logs results

set -euo pipefail

# Configuration
REPO_ROOT="${REPO_ROOT:-/opt/aitbc}"
# Overridable so a test run does not append to the production health log, matching the
# REPO_ROOT convention directly above (V23-98).
LOG_DIR="${LOG_DIR:-/var/log/aitbc}"
HEALTH_CHECK_LOG="$LOG_DIR/health_check.log"

# #2787: env files are parsed, never sourced — `source` executes $(...),
# backticks and unbalanced quotes inside secret-bearing files. Role/redis
# lookups go through the systemd EnvironmentFile reader instead.
SYSTEMD_ENV_READER="$(cd "$(dirname "${BASH_SOURCE[0]}")/../utils" && pwd)/systemd-env.sh"
env_file_get() { "$SYSTEMD_ENV_READER" get "$1" "$2" 2>/dev/null || true; }
ALERT_THRESHOLD_CPU=80
ALERT_THRESHOLD_MEM=80
ALERT_THRESHOLD_DISK=90

# Colors for output
RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
BLUE='\033[0;34m'
NC='\033[0m' # No Color

# Known HTTP health endpoints. This is the catalogue, not the probe list.
# The probe list is built from the node's role so a shop or follower is not
# blamed for hub-only units it is correct not to run (V23-92).
declare -A ALL_SERVICE_ENDPOINTS=(
    ["aitbc-blockchain-rpc"]="http://localhost:8202/health"
    ["aitbc-wallet"]="http://localhost:8108/health"
    ["aitbc-trading"]="http://localhost:8104/health"
    ["aitbc-governance"]="http://localhost:8105/health"
    ["aitbc-coordinator-api"]="http://localhost:8203/health"
    ["aitbc-api-gateway"]="http://localhost:8201/health"
    ["aitbc-exchange"]="http://localhost:8106/health"
    ["aitbc-market"]="http://localhost:8102/health"
    ["aitbc-agent-coordinator"]="http://localhost:8107/health"
    ["aitbc-blockchain-explorer"]="http://localhost:8100/health"
    ["aitbc-blockchain-event-bridge"]="http://localhost:8205/health"
    ["aitbc-gpu"]="http://localhost:8101/health"
    ["aitbc-edge"]="http://localhost:8111/health"
    ["aitbc-pool-hub"]="http://localhost:8210/health"
    # Absent until V23-98. Pool Hub was not the exception -- all six of these were
    # listening and answering /health 200 while this map watched five services and two
    # that are not installed on this host at all.
    ["aitbc-monitoring"]="http://localhost:8002/health"
)

# Role lists track the deployed fleet, not the install-time ideal in
# scripts/deployment/setup.sh get_services_for_role() (#2423): the shop
# node (node2) has no coordinator-api, pool-hub or market units — those
# are hub-side services — so listing them made every shop probe set
# include units systemd does not have. whisper/ffmpeg/hermes-agent have
# no HTTP health endpoint; they are covered by the systemd status pass.
# Units without an HTTP health port (node, p2p, miner, recovery, backup,
# bridge-monitor) stay off the endpoint map and are still covered by
# the systemd status check when they appear in ROLE_SERVICES.
_BASE_SERVICES=(
    aitbc-blockchain-node
    aitbc-blockchain-rpc
    aitbc-wallet
    aitbc-recovery
    aitbc-monitoring
    aitbc-backup.timer
    aitbc-trading
    aitbc-governance
)
_HUB_SERVICES=(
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
_FOLLOWER_SERVICES=(
    aitbc-blockchain-explorer
)
_SHOP_SERVICES=(
    aitbc-gpu
    aitbc-miner
    aitbc-edge
    aitbc-api-gateway
    aitbc-whisper
    aitbc-ffmpeg
    aitbc-hermes-agent
)

_node_role() {
    # Capture the caller's env first. Sourcing the files would otherwise
    # overwrite a pinned BLOCKCHAIN_MODE/MARKET_ROLE (used by the suite and
    # by operators testing a role on a box that is already configured).
    local pinned_mode="${BLOCKCHAIN_MODE:-}" pinned_market="${MARKET_ROLE:-}" pinned_hw="${HARDWARE_PROFILE:-}"
    local blockchain_mode="" market_role="" hardware_profile=""
    # node.env wins over blockchain.env per key, matching the old
    # source-order precedence (#2787).
    for _env_file in /etc/aitbc/blockchain.env /etc/aitbc/node.env; do
        [ -f "$_env_file" ] || continue
        _v=$(env_file_get "$_env_file" BLOCKCHAIN_MODE); [ -n "$_v" ] && blockchain_mode="$_v"
        _v=$(env_file_get "$_env_file" MARKET_ROLE); [ -n "$_v" ] && market_role="$_v"
        _v=$(env_file_get "$_env_file" HARDWARE_PROFILE); [ -n "$_v" ] && hardware_profile="$_v"
    done
    unset _env_file _v
    blockchain_mode="${pinned_mode:-${blockchain_mode}}"
    market_role="${pinned_market:-${market_role}}"
    hardware_profile="${pinned_hw:-${hardware_profile}}"
    if [ "${blockchain_mode}" = "hub" ]; then
        echo "hub"
    elif [ "${market_role}" = "shop" ] && [ "${hardware_profile}" = "gpu" ]; then
        echo "shop"
    elif [ "${market_role}" = "customer" ]; then
        echo "customer"
    else
        echo "follower"
    fi
}

_services_for_role() {
    local role="${1:-follower}"
    local services=("${_BASE_SERVICES[@]}")
    case "$role" in
        hub) services+=("${_HUB_SERVICES[@]}") ;;
        follower) services+=("${_FOLLOWER_SERVICES[@]}") ;;
        shop)
            services+=("${_SHOP_SERVICES[@]}")
            services+=("${_FOLLOWER_SERVICES[@]}")
            ;;
        customer) ;;
        *) services+=("${_FOLLOWER_SERVICES[@]}") ;;
    esac
    printf '%s\n' "${services[@]}"
}

declare -A SERVICE_ENDPOINTS=()
ROLE="$(_node_role)"
ROLE_SERVICES=()
while IFS= read -r svc; do
    [ -n "$svc" ] || continue
    ROLE_SERVICES+=("$svc")
    if [ -n "${ALL_SERVICE_ENDPOINTS[$svc]+x}" ]; then
        SERVICE_ENDPOINTS["$svc"]="${ALL_SERVICE_ENDPOINTS[$svc]}"
    fi
done < <(_services_for_role "$ROLE")

# Units in systemd's failed state that the role list does not already cover.
# The role list decides what *should* run; systemd decides what *did* fail —
# a unit outside the list (operator-linked monitor, demoted leftover) used to
# be invisible here, so the summary could print "clean" over a failed unit.
check_failed_units() {
    local unit base
    while IFS= read -r unit; do
        [ -n "$unit" ] || continue
        base="${unit%.service}"
        local covered=false svc
        for svc in "${ROLE_SERVICES[@]:-}"; do
            if [ "$unit" = "$svc" ] || [ "$base" = "$svc" ]; then
                covered=true; break
            fi
        done
        [ "$covered" = true ] && continue
        error "$unit is in a failed state (not in the role list)"
        TOTAL_ERRORS=$((TOTAL_ERRORS + 1))
    done < <(systemctl list-units --type=service --state=failed --no-legend --plain --no-pager 'aitbc-*' 2>/dev/null | awk '{print $1}')
}

# Logging functions
log() {
    local msg
    msg="[$(date +'%Y-%m-%d %H:%M:%S')] $1"
    echo -e "${BLUE}$msg${NC}"
    echo "$msg" >> "$HEALTH_CHECK_LOG" 2>/dev/null || true
}

error() {
    local msg
    msg="[$(date +'%Y-%m-%d %H:%M:%S')] ERROR: $1"
    echo -e "${RED}$msg${NC}"
    echo "$msg" >> "$HEALTH_CHECK_LOG" 2>/dev/null || true
}

success() {
    local msg
    msg="[$(date +'%Y-%m-%d %H:%M:%S')] SUCCESS: $1"
    echo -e "${GREEN}$msg${NC}"
    echo "$msg" >> "$HEALTH_CHECK_LOG" 2>/dev/null || true
}

warning() {
    local msg
    msg="[$(date +'%Y-%m-%d %H:%M:%S')] WARNING: $1"
    echo -e "${YELLOW}$msg${NC}"
    echo "$msg" >> "$HEALTH_CHECK_LOG" 2>/dev/null || true
}

# Initialize log directory
init_logging() {
    mkdir -p "$LOG_DIR"
    touch "$HEALTH_CHECK_LOG"
}

# Check systemd service status
check_service_status() {
    local service="$1"

    if systemctl is-active --quiet "$service"; then
        success "$service is running"
        return 0
    elif systemctl is-failed --quiet "$service"; then
        error "$service has failed"
        return 1
    else
        warning "$service is inactive"
        return 2
    fi
}

# Is this unit installed on this host at all?
#
# SERVICE_ENDPOINTS is one map shared across every kind of node, and this one is a
# follower/shop node: aitbc-exchange and aitbc-agent-coordinator have never been
# installed here. Counting an absent unit as a failure made the script exit 1 on every
# run regardless of what was actually wrong, which is a plausible reason nobody ever
# scheduled it. Absent is not down.
service_is_installed() {
    [[ "$(systemctl is-enabled "$1" 2>/dev/null || true)" != "not-found" ]]
}

# Systemd check for one service, skipping units this host does not have.
#
# It also keeps "inactive" a warning. check_service_status draws a three-way distinction --
# running, failed, inactive -- and returns 0, 1, 2 for them. Every call site was
# `check_service_status "$s" || TOTAL_ERRORS=$((TOTAL_ERRORS + 1))`, and `||` fires on any
# non-zero, so that collapsed back to two and the warning path was unreachable. This makes
# the counters agree with what the function already says.
#
# Returns non-zero only when the service was skipped, so callers can skip the follow-on
# resource check too.
check_installed_service() {
    local service="$1"

    if ! service_is_installed "$service"; then
        log "$service is not installed on this host, skipping"
        TOTAL_SKIPPED=$((TOTAL_SKIPPED + 1))
        return 1
    fi

    local rc=0
    check_service_status "$service" || rc=$?
    case $rc in
        0) ;;
        2) TOTAL_WARNINGS=$((TOTAL_WARNINGS + 1)) ;;
        *) TOTAL_ERRORS=$((TOTAL_ERRORS + 1)) ;;
    esac
    return 0
}

# Endpoint counterpart: an absent unit is skipped, not reported unreachable.
check_installed_endpoint() {
    local service="$1"

    if ! service_is_installed "$service"; then
        log "$service is not installed on this host, skipping"
        TOTAL_SKIPPED=$((TOTAL_SKIPPED + 1))
        return 0
    fi

    check_endpoint_health "$service" "${SERVICE_ENDPOINTS[$service]}" || TOTAL_ERRORS=$((TOTAL_ERRORS + 1))
}

# Check API endpoint health
check_endpoint_health() {
    local service="$1"
    local url="$2"

    if ! command -v curl &> /dev/null; then
        warning "curl not available, skipping endpoint check for $service"
        return 0
    fi

    if curl -sf --max-time 10 "$url" > /dev/null 2>&1; then
        success "$service endpoint is healthy ($url)"
        return 0
    else
        error "$service endpoint is unhealthy ($url)"
        return 1
    fi
}

# Check service resource usage
check_resource_usage() {
    local service="$1"

    # Timer and oneshot units do not have a persistent main process.
    if [[ "$service" == *.timer ]]; then
        log "$service is a timer unit, skipping resource check"
        return 0
    fi

    local unit_type active_state
    unit_type=$(systemctl show -p Type --value "$service" 2>/dev/null || echo "")
    active_state=$(systemctl show -p ActiveState --value "$service" 2>/dev/null || echo "")

    if [[ "$unit_type" == "oneshot" ]]; then
        log "$service is a oneshot unit, skipping resource check"
        return 0
    fi

    if [[ "$active_state" != "active" ]]; then
        log "$service is not active, skipping resource check"
        return 0
    fi

    # Get PID of service
    local pid
    pid=$(systemctl show -p MainPID --value "$service" 2>/dev/null || echo "")

    if [[ -z "$pid" ]] || [[ "$pid" == "0" ]]; then
        warning "Cannot get PID for $service"
        return 0
    fi

    local breach=0

    # Check CPU usage
    if [[ -f "/proc/$pid/stat" ]]; then
        local cpu_usage
        cpu_usage=$(ps -p "$pid" -o %cpu --no-headers 2>/dev/null | tr -d ' ' || echo "0")
        local cpu_int=${cpu_usage%.*}
        if [[ $cpu_int -gt $ALERT_THRESHOLD_CPU ]]; then
            error "$service CPU usage high: ${cpu_usage}%"
            breach=1
        else
            log "$service CPU usage: ${cpu_usage}%"
        fi
    fi

    # Check memory usage
    local mem_usage
    mem_usage=$(ps -p "$pid" -o %mem --no-headers 2>/dev/null | tr -d ' ' || echo "0")
    local mem_int=${mem_usage%.*}
    if [[ $mem_int -gt $ALERT_THRESHOLD_MEM ]]; then
        error "$service memory usage high: ${mem_usage}%"
        breach=1
    else
        log "$service memory usage: ${mem_usage}%"
    fi
    return $breach
}

# Check disk usage
check_disk_usage() {
    local path="${1:-/var/lib/aitbc}"

    if [[ ! -d "$path" ]]; then
        warning "Path $path does not exist"
        return 0
    fi

    local disk_usage
    disk_usage=$(df "$path" | awk 'NR==2 {print $5}' | tr -d '%' || echo "0")
    local disk_int=${disk_usage%.*}

    if [[ $disk_int -gt $ALERT_THRESHOLD_DISK ]]; then
        error "Disk usage high for $path: ${disk_usage}%"
        return 1
    else
        log "Disk usage for $path: ${disk_usage}%"
    fi
}

# Check system memory
check_system_memory() {
    local mem_info
    mem_info=$(free | awk '/^(Mem|Speicher):/ {print $2, $3}' || true)
    local total
    total=$(echo "$mem_info" | awk '{print $1}')
    local used
    used=$(echo "$mem_info" | awk '{print $2}')
    if [[ -z "$total" || -z "$used" || "$total" -eq 0 ]]; then
        warning "Could not determine system memory usage"
        return 0
    fi
    local percent=$((used * 100 / total))

    if [[ $percent -gt $ALERT_THRESHOLD_MEM ]]; then
        error "System memory usage high: ${percent}%"
        return 1
    else
        log "System memory usage: ${percent}%"
    fi
}

# Height gap vs the hub that still counts as synced (#3198). Matches the
# `aitbc sync status --gap-threshold` default; override with
# AITBC_HEALTH_SYNC_GAP for slower chains.
SYNC_GAP_THRESHOLD="${AITBC_HEALTH_SYNC_GAP:-5}"

# Hub/peer RPC base URL for the sync comparison. AITBC_HEALTH_HUB_URL wins;
# otherwise DEFAULT_PEER_RPC_URL from the env files (node.env over
# blockchain.env, same precedence as _node_role).
_hub_rpc_url() {
    if [ -n "${AITBC_HEALTH_HUB_URL:-}" ]; then
        printf '%s' "$AITBC_HEALTH_HUB_URL"
        return 0
    fi
    local url=""
    local f v
    # AITBC_HEALTH_ENV_DIR exists so tests can point the lookup at a scratch
    # dir instead of the host's real /etc/aitbc.
    local env_dir="${AITBC_HEALTH_ENV_DIR:-/etc/aitbc}"
    for f in "$env_dir/blockchain.env" "$env_dir/node.env"; do
        [ -f "$f" ] || continue
        v=$(env_file_get "$f" DEFAULT_PEER_RPC_URL)
        [ -n "$v" ] && url="$v"
    done
    printf '%s' "$url"
}

# Fetch "$1/rpc/head" as JSON; empty on any failure.
_fetch_head() {
    curl -sf --max-time 10 "$1/rpc/head" 2>/dev/null || true
}

# Compare the local head against the hub's. A bare height proves the node
# answers but not that it is on the canonical chain — a stalled or forked
# follower used to pass this check (#3198). Returns 0 synced / 1 diverged.
# An unreachable or unconfigured hub degrades to a warning, not a failure:
# a hub outage must not fail every follower's health check.
_check_sync_vs_hub() {
    local local_height="$1" local_hash="$2"

    if [ "$ROLE" = "hub" ]; then
        log "Node role is hub; local head is the reference, skipping peer comparison"
        return 0
    fi

    local hub_url peer_head peer_height peer_hash gap
    hub_url=$(_hub_rpc_url)
    if [ -z "$hub_url" ]; then
        log "No hub/peer URL configured (AITBC_HEALTH_HUB_URL or DEFAULT_PEER_RPC_URL); sync comparison skipped"
        return 0
    fi

    peer_head=$(_fetch_head "$hub_url")
    if [ -z "$peer_head" ]; then
        warning "Hub head unreachable at $hub_url; sync vs hub unverified"
        return 0
    fi
    peer_height=$(printf '%s' "$peer_head" | jq -r '.height' 2>/dev/null)
    peer_hash=$(printf '%s' "$peer_head" | jq -r '.hash // .last_block_hash // empty' 2>/dev/null)
    if ! [[ "$peer_height" =~ ^[0-9]+$ ]]; then
        warning "Hub head response has no numeric height; sync vs hub unverified"
        return 0
    fi

    gap=$((peer_height - local_height))
    if [ "$gap" -gt "$SYNC_GAP_THRESHOLD" ]; then
        warning "Blockchain behind hub by $gap blocks (local $local_height, hub $peer_height)"
        return 1
    elif [ "$gap" -lt "-$SYNC_GAP_THRESHOLD" ]; then
        warning "Blockchain ahead of hub by $((-gap)) blocks (local $local_height, hub $peer_height) — possible fork"
        return 1
    elif [ "$gap" -eq 0 ] && [ -n "$peer_hash" ] && [ -n "$local_hash" ] && [ "$peer_hash" != "$local_hash" ]; then
        warning "Blockchain at hub height $local_height but head hash differs — possible fork"
        return 1
    fi

    log "Blockchain synced with hub (gap $gap, height $local_height)"
    return 0
}

# Check blockchain sync status
check_blockchain_sync() {
    local rpc_url="http://localhost:8202"

    if ! command -v curl &> /dev/null || ! command -v jq &> /dev/null; then
        warning "curl or jq not available, skipping blockchain sync check"
        return 0
    fi

    local head_json block_height block_hash
    head_json=$(_fetch_head "$rpc_url")
    block_height=$(printf '%s' "$head_json" | jq -r '.height' 2>/dev/null || echo "0")
    block_hash=$(printf '%s' "$head_json" | jq -r '.hash // .last_block_hash // empty' 2>/dev/null)

    if [[ "$block_height" != "0" ]] && [[ "$block_height" != "null" ]] && [[ "$block_height" =~ ^[0-9]+$ ]]; then
        success "Blockchain current height: $block_height"
    else
        warning "Could not retrieve blockchain height"
        return 1
    fi

    _check_sync_vs_hub "$block_height" "$block_hash"
}

# Check database connectivity
check_database() {
    if command -v psql &> /dev/null; then
        if pg_isready -h localhost -p 5432 &> /dev/null; then
            success "PostgreSQL is reachable"
            return 0
        else
            error "PostgreSQL is not reachable"
            return 1
        fi
    fi

    # psql is not installed. Only warn if PostgreSQL is supposed to be on this host.
    if systemctl is-enabled postgresql &> /dev/null; then
        warning "psql not available, skipping database check"
        return 0
    fi

    log "PostgreSQL not installed on this host, skipping database check"
    return 0
}

# Check Redis connectivity
# Redis is usually authenticated. Pull REDIS_URL from the environment or the
# secrets file so the ping actually proves reachability rather than a NOAUTH
# response.
check_redis() {
    if ! command -v redis-cli &> /dev/null; then
        warning "redis-cli not available, skipping Redis check"
        return 0
    fi

    if [ -z "${REDIS_URL:-}" ] && [ -f "/etc/aitbc/blockchain-secrets.env" ]; then
        REDIS_URL=$(env_file_get /etc/aitbc/blockchain-secrets.env REDIS_URL)
        [ -n "$REDIS_URL" ] && export REDIS_URL
    fi

    # redis-cli 8.x rejects URLs with an empty username even when the password
    # is for the default user. Export REDISCLI_AUTH and use a plain localhost ping.
    if [ -n "${REDIS_URL:-}" ] && [ -z "${REDISCLI_AUTH:-}" ]; then
        REDISCLI_AUTH=$(printf '%s' "$REDIS_URL" | sed -n 's#^[^:]*://\([^:]*\):\([^@]*\)@.*#\2#p')
        export REDISCLI_AUTH
    fi

    local redis_ping
    redis_ping=$(redis-cli -h localhost ping 2>/dev/null | tr -d '\r')

    if [ "$redis_ping" = "PONG" ]; then
        success "Redis is reachable"
        return 0
    else
        error "Redis is not reachable"
        return 1
    fi
}

# Check network connectivity
check_network() {
    local target_host="8.8.8.8"

    if ping -c 1 -W 2 "$target_host" &> /dev/null; then
        success "Network connectivity OK (ping to $target_host)"
        return 0
    fi

    # Some hosts block ICMP. Fall back to an actual HTTPS probe to the local Gitea.
    if command -v curl &> /dev/null && curl -fsI --max-time 5 "${AITBC_HEALTH_URL:-https://github.com}" &> /dev/null; then
        success "Network connectivity OK (HTTPS to ${AITBC_HEALTH_URL:-github.com})"
        return 0
    fi

    error "Network connectivity failed (ping to $target_host and HTTPS to ${AITBC_HEALTH_URL:-github.com})"
    return 1
}

# Main health check function
main() {
    local check_type="${1:-all}"

    init_logging

    log "=== Starting AITBC Health Check ==="
    log "Check type: $check_type"
    log "Node role: $ROLE (${#ROLE_SERVICES[@]} units, ${#SERVICE_ENDPOINTS[@]} HTTP endpoints)"
    echo ""

    TOTAL_ERRORS=0
    TOTAL_WARNINGS=0
    TOTAL_SKIPPED=0

    case "$check_type" in
        "services")
            log "Checking systemd services..."
            echo ""

            for service in "${ROLE_SERVICES[@]}"; do
                check_installed_service "$service" || continue
                check_resource_usage "$service" || TOTAL_ERRORS=$((TOTAL_ERRORS + 1))
            done
            check_failed_units
            ;;
        "endpoints")
            log "Checking API endpoints..."
            echo ""

            for service in "${!SERVICE_ENDPOINTS[@]}"; do
                check_installed_endpoint "$service"
            done
            ;;
        "resources")
            log "Checking resource usage..."
            echo ""

            check_disk_usage "/var/lib/aitbc" || TOTAL_ERRORS=$((TOTAL_ERRORS + 1))
            check_system_memory || TOTAL_ERRORS=$((TOTAL_ERRORS + 1))
            ;;
        "blockchain")
            log "Checking blockchain status..."
            echo ""

            check_blockchain_sync || TOTAL_WARNINGS=$((TOTAL_WARNINGS + 1))
            ;;
        "infrastructure")
            log "Checking infrastructure..."
            echo ""

            check_database || TOTAL_ERRORS=$((TOTAL_ERRORS + 1))
            check_redis || TOTAL_ERRORS=$((TOTAL_ERRORS + 1))
            check_network || TOTAL_ERRORS=$((TOTAL_ERRORS + 1))
            ;;
        "all")
            log "Running comprehensive health check..."
            echo ""

            # Check services
            log "--- Service Status ---"
            for service in "${ROLE_SERVICES[@]}"; do
                check_installed_service "$service" || continue
                check_resource_usage "$service" || TOTAL_ERRORS=$((TOTAL_ERRORS + 1))
            done
            check_failed_units
            echo ""

            # Check endpoints
            log "--- API Endpoints ---"
            for service in "${!SERVICE_ENDPOINTS[@]}"; do
                check_installed_endpoint "$service"
            done
            echo ""

            # Check resources
            log "--- Resource Usage ---"
            check_disk_usage "/var/lib/aitbc" || TOTAL_ERRORS=$((TOTAL_ERRORS + 1))
            check_system_memory || TOTAL_ERRORS=$((TOTAL_ERRORS + 1))
            echo ""

            # Check blockchain
            log "--- Blockchain Status ---"
            check_blockchain_sync || TOTAL_WARNINGS=$((TOTAL_WARNINGS + 1))
            echo ""

            # Check infrastructure
            log "--- Infrastructure ---"
            check_database || TOTAL_ERRORS=$((TOTAL_ERRORS + 1))
            check_redis || TOTAL_ERRORS=$((TOTAL_ERRORS + 1))
            check_network || TOTAL_ERRORS=$((TOTAL_ERRORS + 1))
            ;;
        *)
            echo "Usage: $0 {all|services|endpoints|resources|blockchain|infrastructure}"
            echo ""
            echo "Check types:"
            echo "  all            - Run all health checks"
            echo "  services       - Check systemd service status"
            echo "  endpoints      - Check API endpoint health"
            echo "  resources      - Check resource usage (CPU, memory, disk)"
            echo "  blockchain     - Check blockchain sync status"
            echo "  infrastructure  - Check database, Redis, network"
            exit 1
            ;;
    esac

    echo ""
    log "=== Health Check Complete ==="

    if [[ $TOTAL_SKIPPED -gt 0 ]]; then
        log "$TOTAL_SKIPPED check(s) skipped: unit not installed on this host"
    fi

    if [[ $TOTAL_ERRORS -eq 0 ]] && [[ $TOTAL_WARNINGS -eq 0 ]]; then
        success "All health checks passed"
        exit 0
    elif [[ $TOTAL_ERRORS -eq 0 ]]; then
        warning "Health checks passed with $TOTAL_WARNINGS warning(s)"
        exit 0
    else
        error "Health checks failed with $TOTAL_ERRORS error(s) and $TOTAL_WARNINGS warning(s)"
        exit 1
    fi
}

# Handle script interruption
trap 'error "Script interrupted"; exit 130' INT TERM

if [[ "${BASH_SOURCE[0]}" == "$0" ]]; then
    main "$@"
fi
