#!/usr/bin/env bash
# Smoke check: every validator must report /ready AND a sealed block
# (height >= 1) on /rpc/head. Polls with a deadline — never a fixed sleep —
# and fails if any node lags, because a mesh where three nodes converge and
# one silently stalls is not a working mesh.
#
# Env knobs match up.sh: *_RPC_PORT host ports, CHECK_TIMEOUT seconds.
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")"

declare -A PORTS=(
    [hub]=${HUB_RPC_PORT:-8202}
    [follower-1]=${FOLLOWER_1_RPC_PORT:-8203}
    [follower-2]=${FOLLOWER_2_RPC_PORT:-8204}
    [follower-3]=${FOLLOWER_3_RPC_PORT:-8205}
)
NODES=(hub follower-1 follower-2 follower-3)
TIMEOUT=${CHECK_TIMEOUT:-600}
DEADLINE=$(( $(date +%s) + TIMEOUT ))

json_field() { python3 -c 'import json,sys; print(json.load(sys.stdin)[sys.argv[1]])' "$1"; }

get_json() { curl -sf --max-time 5 "$1" 2>/dev/null || true; }

echo "waiting for /ready on all validators (timeout ${TIMEOUT}s)..."
while :; do
    pending=()
    for n in "${NODES[@]}"; do
        body=$(get_json "http://127.0.0.1:${PORTS[$n]}/ready")
        [ "$(printf '%s' "$body" | json_field status 2>/dev/null || true)" = "ready" ] || pending+=("$n")
    done
    [ ${#pending[@]} -eq 0 ] && break
    if [ "$(date +%s)" -ge "$DEADLINE" ]; then
        echo "FAIL: /ready never came up on: ${pending[*]}" >&2
        exit 1
    fi
    sleep 5
done
echo "all validators ready"

DEADLINE=$(( $(date +%s) + TIMEOUT ))
echo "waiting for sealed blocks (height >= 1) on all validators..."
while :; do
    pending=()
    heights=()
    for n in "${NODES[@]}"; do
        body=$(get_json "http://127.0.0.1:${PORTS[$n]}/rpc/head")
        h=$(printf '%s' "$body" | json_field height 2>/dev/null || echo "")
        case "$h" in ''|*[!0-9]*) pending+=("$n"); heights+=("$n=?");; *)
            if [ "$h" -ge 1 ]; then heights+=("$n=$h"); else pending+=("$n"); heights+=("$n=$h"); fi;;
        esac
    done
    [ ${#pending[@]} -eq 0 ] && break
    if [ "$(date +%s)" -ge "$DEADLINE" ]; then
        echo "FAIL: no sealed blocks on: ${pending[*]} (heights: ${heights[*]})" >&2
        exit 1
    fi
    printf '  %s\r' "waiting: ${heights[*]}   "
    sleep 10
done
echo
echo "waiting for head-hash agreement (one identical non-empty hash on all validators)..."
DEADLINE=$(( $(date +%s) + TIMEOUT ))
while :; do
    hashes=()
    all_present=1
    for n in "${NODES[@]}"; do
        body=$(get_json "http://127.0.0.1:${PORTS[$n]}/rpc/head")
        h=$(printf '%s' "$body" | json_field hash 2>/dev/null || echo "")
        hashes+=("$n=${h:-none}")
        [ -n "$h" ] || all_present=0
    done
    if [ "$all_present" -eq 1 ]; then
        agree=1
        first="${hashes[0]#*=}"
        for entry in "${hashes[@]}"; do
            [ "${entry#*=}" = "$first" ] || { agree=0; break; }
        done
        [ "$agree" -eq 1 ] && break
    fi
    if [ "$(date +%s)" -ge "$DEADLINE" ]; then
        echo "FAIL: validators did not converge to one head hash:" >&2
        printf '  %s\n' "${hashes[@]}" >&2
        exit 1
    fi
    printf '  %s\r' "waiting: ${hashes[*]}   "
    sleep 5
done
echo
summary=()
for n in "${NODES[@]}"; do
    body=$(get_json "http://127.0.0.1:${PORTS[$n]}/rpc/head")
    h=$(printf '%s' "$body" | json_field height 2>/dev/null || echo "?")
    hash=$(printf '%s' "$body" | json_field hash 2>/dev/null || echo "?")
    summary+=("$n=h$h")
    printf '  %-12s height=%s hash=%s\n' "$n" "$h" "$hash"
done
echo "smoke OK — converged head ${hashes[0]#*=} — ${summary[*]}"
