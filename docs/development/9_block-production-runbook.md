# Block Production Operational Runbook

## Architecture Overview

```
Clients → RPC /transaction → Mempool → PoA Proposer → Block (with Transactions)
                                      ↓
                              Circuit Breaker
                              (graceful degradation)
```

## Configuration

| Setting | Default | Env Var | Description |
|---------|---------|---------|-------------|
| `block_time_seconds` | 2 | `BLOCK_TIME_SECONDS` | Block interval |
| `max_block_size_bytes` | 1,000,000 | `MAX_BLOCK_SIZE_BYTES` | Max block size (1 MB) |
| `max_txs_per_block` | 500 | `MAX_TXS_PER_BLOCK` | Max transactions per block |
| `min_fee` | 0 | `MIN_FEE` | Minimum fee to accept into mempool |
| `mempool_backend` | memory | `MEMPOOL_BACKEND` | "memory" or "database" |
| `mempool_max_size` | 10,000 | `MEMPOOL_MAX_SIZE` | Max pending transactions |
| `circuit_breaker_threshold` | 5 | `CIRCUIT_BREAKER_THRESHOLD` | Failures before circuit opens |
| `circuit_breaker_timeout` | 30 | `CIRCUIT_BREAKER_TIMEOUT` | Seconds before half-open retry |

## Mempool Backends

### In-Memory (default)

- Fast, no persistence
- Lost on restart
- Suitable for devnet/testnet

### Database-backed (SQLite)

- Persistent across restarts
- Shared between services via file
- Set `MEMPOOL_BACKEND=database`

## Monitoring Metrics

### Block Production

- `blocks_proposed_total` — Total blocks proposed
- `chain_head_height` — Current chain height
- `poa_last_block_interval_seconds` / `block_interval_seconds` — Observed interval between blocks
- `poa_proposer_stalled_iterations_total` / `poa_proposer_switches_total` — Proposer loop health

### Mempool

- `mempool_size` — Current pending transaction count
- `mempool_tx_added_total` — Total transactions added
- `mempool_tx_drained_total` — Total transactions included in blocks
- `mempool_evictions_total` — Transactions evicted (low fee)

> The dedicated block-production circuit-breaker metrics
> (`circuit_breaker_state`, `circuit_breaker_trips_total`,
> `blocks_skipped_circuit_breaker_total`) no longer exist — the
> `CIRCUIT_BREAKER_*` settings remain but nothing emits those series. Watch
> `rpc_server_errors_total` and proposer-loop metrics instead.

### RPC

- `rpc_requests_total` — Total RPC requests
- `rpc_request_duration_seconds` — RPC request latency
- `rpc_server_errors_total` — Server-side RPC errors
- `rpc_client_errors_total` — Client-side RPC errors
- `rpc_rate_limited_total` — Rate-limited requests

## Troubleshooting

### Empty blocks (tx_count=0)

1. Check mempool size: `GET /metrics` → `mempool_size`
2. Verify transactions are being submitted: `rpc_requests_total` on `/rpc/transaction`
3. Check `rpc_server_errors_total` for rejected submissions
4. Verify block size limits aren't too restrictive

### Proposer loop stalled

1. Check `poa_proposer_stalled_iterations_total` and `poa_proposer_switches_total`
2. Review logs for repeated failures
3. Check database connectivity
4. If persistent, restart the node

### Mempool full

1. Check `mempool_size` vs `MEMPOOL_MAX_SIZE`
2. Low-fee transactions are auto-evicted
3. Increase `MEMPOOL_MAX_SIZE` or raise `MIN_FEE`

### High block build time

1. Check `blockchain_block_processing_duration_seconds` / `rpc_request_duration_seconds`
2. Reduce `MAX_TXS_PER_BLOCK` if too slow
3. Consider database mempool for large volumes
4. Check disk I/O if using SQLite backend

### Transaction not included in block

1. Verify transaction was accepted: check `tx_hash` in response
2. Check fee is competitive (higher fee = higher priority)
3. Check transaction size vs `MAX_BLOCK_SIZE_BYTES`
4. Transaction may be queued — check `mempool_size`
