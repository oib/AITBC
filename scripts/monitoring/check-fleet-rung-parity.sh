#!/bin/bash
# Cross-host state-transition rung-height parity check (#5153).
#
# Reads the STATE_TRANSITION_V*_HEIGHT lines of the canonical blockchain.env
# on every given host over ssh and compares them as a set of key=value pairs.
# Validators resolving different rung heights apply different consensus rules
# at the same block — the #5153 audit found hub1 one pin short of a chain
# split. The #5131 startup check only looks at files on its own host; this
# is the cross-host half.
#
# Usage:
#   check-fleet-rung-parity.sh host1 host2 [host3 ...]
#   FLEET_HOSTS="host1 host2" check-fleet-rung-parity.sh
#
# Exit 0: identical rung sets everywhere. Exit 1: divergence, unreadable
# host, or no hosts given — parity unknown is a failure, never a pass.
#
# Overrides (test harnesses must use these, never the real fleet):
#   RUNG_ENV_PATH  remote file to read     (default /etc/aitbc/blockchain.env)
#   SSH_CMD        ssh binary/stub         (default ssh)
#   SSH_OPTS       extra ssh options       (default BatchMode+ConnectTimeout)
set -euo pipefail

ENV_PATH="${RUNG_ENV_PATH:-/etc/aitbc/blockchain.env}"
SSH_CMD="${SSH_CMD:-ssh}"
SSH_OPTS="${SSH_OPTS:--o BatchMode=yes -o ConnectTimeout=10}"

if [ "$#" -gt 0 ]; then
    HOSTS=("$@")
elif [ -n "${FLEET_HOSTS:-}" ]; then
    # shellcheck disable=SC2206 # deliberate word splitting on the host list
    HOSTS=(${FLEET_HOSTS})
else
    echo "rung-parity: no hosts given (args or FLEET_HOSTS) — parity unknown" >&2
    exit 1
fi

if [ "${#HOSTS[@]}" -lt 2 ]; then
    echo "rung-parity: fewer than two hosts — nothing to compare" >&2
    exit 1
fi

TMPDIR_RUNG="$(mktemp -d)"
trap 'rm -rf "$TMPDIR_RUNG"' EXIT

FAIL=0
declare -A KEYS   # union of all keys seen
declare -A VALUE  # host|key -> value

for host in "${HOSTS[@]}"; do
    # shellcheck disable=SC2086 # SSH_OPTS is a multi-option string — splitting is the point
    if ! out="$("$SSH_CMD" $SSH_OPTS "$host" "grep -E '^STATE_TRANSITION_V[0-9]+_HEIGHT=' '$ENV_PATH' 2>/dev/null || true" 2>"$TMPDIR_RUNG/$host.err")"; then
        echo "rung-parity: FAIL: $host unreadable: $(head -c 120 "$TMPDIR_RUNG/$host.err")" >&2
        FAIL=1
        continue
    fi
    if [ -z "$out" ]; then
        echo "rung-parity: FAIL: $host carries no STATE_TRANSITION lines in $ENV_PATH" >&2
        FAIL=1
        continue
    fi
    while IFS= read -r line; do
        key="${line%%=*}"
        val="${line#*=}"
        KEYS["$key"]=1
        if [ -n "${VALUE["$host|$key"]:-}" ]; then
            echo "rung-parity: FAIL: $host has $key twice in $ENV_PATH" >&2
            FAIL=1
        fi
        VALUE["$host|$key"]="$val"
    done <<< "$out"
done

# Union-matrix comparison: every key must exist with one value on every host.
for key in $(printf '%s\n' "${!KEYS[@]}" | sort -V); do
    reference=""
    reference_host=""
    key_failed=0
    for host in "${HOSTS[@]}"; do
        val="${VALUE["$host|$key"]:-}"
        if [ -z "$val" ]; then
            echo "rung-parity: FAIL: $key missing on $host" >&2
            FAIL=1
            key_failed=1
            continue
        fi
        if [ -z "$reference" ]; then
            reference="$val"
            reference_host="$host"
        elif [ "$val" != "$reference" ]; then
            echo "rung-parity: FAIL: $key diverges: $reference_host=$reference vs $host=$val" >&2
            FAIL=1
            key_failed=1
        fi
    done
    [ "$key_failed" -eq 0 ] && echo "rung-parity: ok: $key=$reference (${#HOSTS[@]} hosts)"
done

if [ "$FAIL" -eq 0 ]; then
    echo "rung-parity: PASS: ${#KEYS[@]} rung heights identical across ${#HOSTS[@]} hosts"
    exit 0
fi
echo "rung-parity: FAIL: validators would not apply the same consensus rules" >&2
exit 1
