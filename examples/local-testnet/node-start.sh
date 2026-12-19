#!/usr/bin/env bash
# Start one local-testnet validator: redis + blockchain node + RPC API.
#
# Mirrors the env layering of the production systemd units
# (apps/blockchain-node/aitbc-blockchain-node.service and
# aitbc-blockchain-rpc.service): each service sees only the env files its
# unit reads, in the unit's order, later files winning. The RPC service is
# launched in a subshell so it never sees validator-secrets.env — exactly
# like the separate systemd units.
set -euo pipefail

REPO=/opt/aitbc
ENVDIR="${AITBC_EXAMPLE_ENVDIR:-/etc/aitbc-local}"
# Incus sets the instance hostname to the instance name, so the default is
# the node name; AITBC_EXAMPLE_NODE still overrides for non-Incus runners.
NODE="${AITBC_EXAMPLE_NODE:-$(hostname)}"
NODE_ENV_DIR="$ENVDIR/env/$NODE"
DATA_DIR="${AITBC_DATA_DIR:-/var/lib/aitbc}"

if [ ! -d "$NODE_ENV_DIR" ]; then
    echo "node-start: no env dir $NODE_ENV_DIR" >&2
    echo "seeded nodes:" >&2
    ls "$ENVDIR/env" >&2 || true
    exit 1
fi

# Install the shared genesis document before first boot. chain.db freezes
# genesis once it exists, so this copy must be if-absent, never overwrite.
if [ ! -f "$ENVDIR/genesis.json" ]; then
    echo "node-start: $ENVDIR/genesis.json missing — did the seed service run?" >&2
    exit 1
fi
CHAIN_ID=$(sed -n 's/^CHAIN_ID=//p' "$NODE_ENV_DIR/blockchain.env" | head -1)
CHAIN_DIR="$DATA_DIR/data/$CHAIN_ID"
mkdir -p "$CHAIN_DIR" /var/log/aitbc /run/aitbc
if [ ! -f "$CHAIN_DIR/genesis.json" ]; then
    cp "$ENVDIR/genesis.json" "$CHAIN_DIR/genesis.json"
fi

redis-server --daemonize yes --save '' --appendonly no --dir "$DATA_DIR" --pidfile /run/aitbc/redis.pid

export PYTHONPATH="$REPO:$REPO/apps/blockchain-node/src"
cd "$REPO"

# RPC service env chain (aitbc-blockchain-rpc.service order). Runs in a
# subshell: systemd gives each unit a clean environment, so the RPC process
# must not inherit the node's validator secrets.
(
    set -a
    . "$NODE_ENV_DIR/blockchain.env"
    . "$NODE_ENV_DIR/node.env"
    . "$NODE_ENV_DIR/aitbc-blockchain-rpc.env"
    . "$NODE_ENV_DIR/blockchain-secrets.env"
    set +a
    export AITBC_FORCE_ENABLE_BLOCK_PRODUCTION=false
    export enable_block_production=false
    export AITBC_RPC_PYTHON="$REPO/venv/bin/python"
    exec "$REPO/apps/blockchain-node/scripts/run-rpc.sh"
) &
RPC_PID=$!

# Node service env chain (aitbc-blockchain-node.service order).
set -a
. "$NODE_ENV_DIR/aitbc-blockchain-node.env"
. "$NODE_ENV_DIR/blockchain.env"
. "$NODE_ENV_DIR/node.env"
. "$NODE_ENV_DIR/blockchain-secrets.env"
. "$NODE_ENV_DIR/validator-secrets.env"
set +a

"$REPO/venv/bin/python" -m aitbc_chain.main &
NODE_PID=$!

shutdown() {
    kill "$NODE_PID" "$RPC_PID" 2>/dev/null || true
}
trap shutdown TERM INT

# Exit when either child dies so the container restart policy can act, and
# propagate the failure status.
set +e
wait -n
status=$?
set -e
shutdown
wait 2>/dev/null || true
exit "$status"
