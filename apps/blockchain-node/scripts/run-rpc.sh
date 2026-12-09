#!/usr/bin/env bash
# PERF-RPC-WORKER-TOPOLOGY-1 (#4510): single-process uvicorn by default.
#
# Fleet measurement (Dec 2026, see the issue evidence): rpc request
# concurrency is far inside one async worker's capacity — the chain db is
# single-writer sqlite, the fleet is read-mostly, and in-flight sampling on
# a dual-chain node shows ~0 connections carrying data at any instant. Every
# process pays the ~98 MiB import floor (#4486) plus its private heap and
# chain.db mappings; the master+2-workers layout cost three floors per
# instance, and per-worker prometheus registries made /metrics
# scrape-lottery inaccurate on top.
#
# RPC_WORKERS=<n> restores the multi-worker model on hosts that need it
# (set in the unit's drop-in); unset/empty means single-process — uvicorn
# then serves in the main process and no master or extra worker exists.
set -euo pipefail

args=(
  --host "${RPC_BIND_HOST:?RPC_BIND_HOST must be set}"
  --port "${RPC_BIND_PORT:?RPC_BIND_PORT must be set}"
  --timeout-keep-alive 30
  --timeout-graceful-shutdown 15
  --limit-concurrency 1000
  --backlog 2048
  --ws-max-size 1048576
  --log-level critical
  --no-access-log
  --proxy-headers
)
if [ -n "${RPC_WORKERS:-}" ]; then
  args+=(--workers "$RPC_WORKERS")
fi

# AITBC_RPC_PYTHON is a test/development override — production units leave it unset.
exec "${AITBC_RPC_PYTHON:-/opt/aitbc/venv/bin/python}" -m uvicorn aitbc_chain.app:app "${args[@]}"
