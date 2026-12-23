#!/bin/bash
# Render the PUBLIC bootstrap env served at /agent/bootstrap.env.
#
# The file is an allowlist-rendered, sanitized copy of the chain config —
# it is NOT /etc/aitbc/blockchain.env. The real file carries live key
# material on a hub (PROPOSER_KEY, VALIDATOR_KEYS) and must never be
# served (V23-58). Only the keys listed in ALLOWED below are copied from
# the live env; everything else comes from the committed open-island
# template.
#
# Usage (on the hub, as root):
#   bash /opt/aitbc/scripts/genesis/render-bootstrap-env.sh
#
# Re-run after rotating FOLLOWER_API_KEY, changing chain endpoints, or any
# STATE_TRANSITION_V*_HEIGHT pin change — the version-gated activation
# runbook carries it as a checklist step (a follower copies this file
# verbatim, so a rung absent here is a rung the follower never resolves).
# `systemctl reload nginx` is not needed — the file is read per request.

set -euo pipefail

TEMPLATE="${TEMPLATE:-/opt/aitbc/examples/blockchain.env.open-island}"
SOURCE_ENV="${SOURCE_ENV:-/etc/aitbc/blockchain.env}"
OUT="${OUT:-/etc/aitbc/bootstrap.env}"

# Allowlist: the ONLY keys copied from the live env. FOLLOWER_API_KEY is
# deliberately public (V23-68): it reaches /coin-requests /register and
# /execute only.
ALLOWED="CHAIN_ID ISLAND_ID SUPPORTED_CHAINS FOLLOWER_API_KEY HUB_DISCOVERY_URL DEFAULT_PEER_RPC_URL GOSSIP_WEBSOCKET_URL"

[ -f "$TEMPLATE" ] || { echo "Missing template: $TEMPLATE" >&2; exit 1; }
[ -f "$SOURCE_ENV" ] || { echo "Missing source env: $SOURCE_ENV" >&2; exit 1; }

value_of() {
    # systemd EnvironmentFile does NOT strip inline comments — 'KEY=VAL # note'
    # keeps ' # note' in the value the service sees. For these allowlisted
    # public keys a '#' can only be corruption, so strip a trailing comment
    # before publishing (#2786).
    grep -E "^${1}=" "$SOURCE_ENV" 2>/dev/null | tail -1 | cut -d= -f2- \
        | sed -E 's/[[:space:]]+#.*$//' | tr -d "'\"" || true
}

# #2786: values are published verbatim into /etc/aitbc/bootstrap.env, a file
# followers parse as KEY=VALUE (and operators may source). Anything with
# whitespace or shell/env metacharacters ($ ` " ' ; & | < > ( )) is a config
# error, not something to escape — refuse rather than emit a corrupt or
# sourceable-injection line. render-website.sh validates the same way.
valid_public_value() {
    [[ "$1" =~ ^[A-Za-z0-9][A-Za-z0-9._~:/?#@%+=,-]*$ ]]
}
valid_chain_list() {
    # single chain/island id — no commas
    [[ "$1" =~ ^[A-Za-z0-9][A-Za-z0-9._-]*$ ]]
}
valid_chain_csv() {
    # SUPPORTED_CHAINS is a comma-separated list of the same ids
    [[ "$1" =~ ^[A-Za-z0-9][A-Za-z0-9._,-]*$ ]]
}

# Collect live allowlisted values first; only strip a template line when the
# live env actually provides a replacement (a missing live value keeps the
# template's entry — e.g. GOSSIP_WEBSOCKET_URL).
LIVE_KEYS=""
for key in $ALLOWED; do
    v="$(value_of "$key")"
    [ -z "$v" ] && continue
    case "$key" in
        CHAIN_ID|ISLAND_ID)
            valid_chain_list "$v" || { echo "Invalid $key in $SOURCE_ENV: $v" >&2; exit 1; } ;;
        SUPPORTED_CHAINS)
            valid_chain_csv "$v" || { echo "Invalid $key in $SOURCE_ENV: $v" >&2; exit 1; } ;;
        *)
            valid_public_value "$v" || { echo "Invalid $key in $SOURCE_ENV: $v" >&2; exit 1; } ;;
    esac
    LIVE_KEYS="$LIVE_KEYS $key"
done
# #5131: STATE_TRANSITION_V*_HEIGHT pins propagate by pattern, not by name —
# the key set proliferates as the chain evolves and a fixed list would go
# stale at the next rung. A follower copies bootstrap.env verbatim into
# /etc/aitbc/blockchain.env — the canonical rung home — so a rung absent
# here is a rung the follower never resolves (AUDIT-BN-V35-PIN-NODE-ONLY-1,
# join strand). Heights are consensus facts visible to every peer, not key
# material; values must be bare integers, anything else is a config error.
declare -A RUNG_VALS=()
# shellcheck disable=SC2034
while IFS= read -r _line; do
    _rk="${_line%%=*}"
    _rv="$(printf '%s' "$_line" | cut -d= -f2- | sed -E 's/[[:space:]]+#.*$//' | tr -d '[:space:]')"
    case "$_rv" in
        ''|*[!0-9]*) echo "Invalid rung height in $SOURCE_ENV: $_line" >&2; exit 1 ;;
    esac
    RUNG_VALS["$_rk"]="$_rv"  # file order: a repeated key keeps its last value, the systemd/pydantic semantics
done < <(grep -E '^STATE_TRANSITION_V[0-9]+_HEIGHT=' "$SOURCE_ENV" 2>/dev/null)
STRIP_RE="^($(echo "${LIVE_KEYS# }" | tr ' ' '|'))="

tmp="$(mktemp)"
{
    echo "# AITBC public bootstrap — sanitized follower configuration."
    echo "# Safe to serve publicly. Do NOT append node or hub key material here;"
    echo "# this file is world-readable at /agent/bootstrap.env."
    echo "# Rendered $(date -u +%Y-%m-%dT%H:%M:%SZ) from $TEMPLATE + allowlisted live values."
    echo
    if [ -n "${LIVE_KEYS# }" ]; then
        grep -vE "$STRIP_RE" "$TEMPLATE"
    else
        cat "$TEMPLATE"
    fi
    echo
    for key in $LIVE_KEYS; do
        echo "${key}=$(value_of "$key")"
    done
    if [ "${#RUNG_VALS[@]}" -gt 0 ]; then
        while IFS= read -r key; do
            echo "${key}=${RUNG_VALS[$key]}"
        done < <(printf '%s\n' "${!RUNG_VALS[@]}" | LC_ALL=C sort)
    fi
} > "$tmp"

install -m 0644 -o root -g root "$tmp" "$OUT"
rm -f "$tmp"

# Safety gate: refuse to publish if key material slipped in.
if grep -qE 'PROPOSER_KEY|VALIDATOR_KEYS|SECRET_KEY|COORDINATOR_API_KEY|BLOCKCHAIN_RPC_API_KEY(_PEERS)?=' "$OUT"; then
    echo "ERROR: $OUT contains private key material — removing." >&2
    rm -f "$OUT"
    exit 1
fi

echo "Wrote $OUT (public, sanitized). Verify:"
grep -cE '^[A-Z_]+=' "$OUT" | xargs echo "  keys:"
