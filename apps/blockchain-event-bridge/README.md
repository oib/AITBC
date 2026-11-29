# blockchain-event-bridge

Bridges AITBC blockchain events to agent/coordinator/market actions.

The service subscribes to the chain's gossip topics and, for each confirmed
block, offers its transactions to the enabled action handlers
(coordinator API, agent daemon, market). It also serves `/health` and
`/metrics/` (Prometheus) on loopback.

## Deployment

- systemd unit: `aitbc-blockchain-event-bridge.service`
- Runs on the hub node only; binds `127.0.0.1:8205` (uvicorn `--host`/`--port`
  in `ExecStart` — there are no `BIND_HOST`/`BIND_PORT` settings).
- Configuration comes from `/etc/aitbc/blockchain.env`, `/etc/aitbc/node.env`
  and `/etc/aitbc/blockchain-secrets.env` (loaded last so the authenticated
  `GOSSIP_BROADCAST_URL` wins). `.env.example` mirrors the unit for local runs.
- `CHAIN_ID` scopes the subscription to `blocks.<chain_id>`; empty falls back
  to the legacy global `blocks` topic.

## Event flow

- `BlockEventSubscriber` consumes `blocks.<chain_id>` gossip. Deliveries are
  deduplicated by `(height, hash)` and a block's transactions only trigger
  actions once `BLOCK_FINALITY_DEPTH` (default 12) higher heights have been
  seen — PBFT re-seal/retry rounds re-publish a height, and acting on the
  first delivery could fire actions for a block that gets replaced.
- `TransactionEventSubscriber` (`transactions` gossip topic) is **off by
  default** — CE-009: that topic is unauthenticated, so forged events would
  reach the action handlers with the bridge's credentials. Transaction data
  still reaches handlers via authenticated block events.
- `ContractEventSubscriber` (Phase 2, `SUBSCRIBE_CONTRACTS`) polls
  `/eth_getLogs`-style contract events with a 12-block finality window.

## Action handlers

Enabled via `ENABLE_AGENT_DAEMON_TRIGGER`, `ENABLE_COORDINATOR_API_TRIGGER`,
`ENABLE_MARKET_TRIGGER` (all default true). The coordinator handler posts to
`COORDINATOR_API_URL` with `COORDINATOR_API_KEY` when set.

## Tests

`pytest` from this directory (see `pytest.ini`).
