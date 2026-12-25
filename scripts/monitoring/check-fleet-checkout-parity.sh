#!/bin/bash
# Cross-host product-checkout HEAD parity (#5303).
#
# Per-host deploy checks compare each node against its own tree; they cannot
# see a mid-rollout spread where hub landed on an older main than node2.
# This is the fleet-wide half: every host must report the same git commit
# for the checkout at REPO_PATH.
#
# Usage:
#   check-fleet-checkout-parity.sh host1 host2 [host3 ...]
#   FLEET_HOSTS="hub hub1 node0 node1 node2" check-fleet-checkout-parity.sh
#
# Exit 0: identical HEAD everywhere. Exit 1: divergence, unreadable host,
# or no hosts given — skew unknown is a failure, never a pass.
#
# Overrides (tests must use these, never the real fleet):
#   AITBC_CHECKOUT_PATH  remote repo path     (default /opt/aitbc)
#   SSH_CMD              ssh binary/stub       (default ssh)
#   SSH_OPTS             extra ssh options     (default BatchMode+ConnectTimeout)
set -euo pipefail

REPO_PATH="${AITBC_CHECKOUT_PATH:-/opt/aitbc}"
SSH_CMD="${SSH_CMD:-ssh}"
SSH_OPTS="${SSH_OPTS:--o BatchMode=yes -o ConnectTimeout=10}"

if [ "$#" -gt 0 ]; then
    HOSTS=("$@")
elif [ -n "${FLEET_HOSTS:-}" ]; then
    # shellcheck disable=SC2206
    HOSTS=(${FLEET_HOSTS})
else
    echo "checkout-parity: no hosts given (args or FLEET_HOSTS) — parity unknown" >&2
    exit 1
fi

if [ "${#HOSTS[@]}" -lt 2 ]; then
    echo "checkout-parity: fewer than two hosts — nothing to compare" >&2
    exit 1
fi

read_sha() {
    local host=$1
    # shellcheck disable=SC2086
    "$SSH_CMD" $SSH_OPTS "$host" "git -C '$REPO_PATH' rev-parse HEAD 2>/dev/null" 2>"$TMPDIR_CP/$host.err"
}

TMPDIR_CP="$(mktemp -d)"
trap 'rm -rf "$TMPDIR_CP"' EXIT

FAIL=0
declare -A SHA

for host in "${HOSTS[@]}"; do
    if ! full="$(read_sha "$host")"; then
        echo "checkout-parity: FAIL: $host unreadable: $(head -c 120 "$TMPDIR_CP/$host.err")" >&2
        FAIL=1
        continue
    fi
    full="${full//$'\n'/}"
    full="${full//$'\r'/}"
    if [ -z "$full" ]; then
        echo "checkout-parity: FAIL: $host returned empty HEAD at $REPO_PATH" >&2
        FAIL=1
        continue
    fi
    if ! printf '%s' "$full" | grep -Eq '^[0-9a-f]{40}$'; then
        echo "checkout-parity: FAIL: $host HEAD not a full sha: ${full:0:20}..." >&2
        FAIL=1
        continue
    fi
    SHA["$host"]="$full"
done

if [ "$FAIL" -ne 0 ]; then
    echo "checkout-parity: FAIL: could not read every host" >&2
    exit 1
fi

reference=""
reference_host=""
for host in "${HOSTS[@]}"; do
    val="${SHA[$host]}"
    if [ -z "$reference" ]; then
        reference="$val"
        reference_host="$host"
    elif [ "$val" != "$reference" ]; then
        echo "checkout-parity: FAIL: HEAD diverges: $reference_host=${reference:0:12} vs $host=${val:0:12}" >&2
        FAIL=1
    fi
done

if [ "$FAIL" -ne 0 ]; then
    echo "checkout-parity: FAIL: fleet checkouts are not on one commit" >&2
    exit 1
fi

echo "checkout-parity: PASS: ${reference:0:12} identical across ${#HOSTS[@]} hosts ($REPO_PATH)"
exit 0
