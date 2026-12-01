# exchange

## Status

**active**

## Description

AITBC Trade Exchange service — order matching and price discovery. FastAPI app (`simple_exchange/main.py`) adapting requests onto the `ExchangeAPIHandler` mixin stack; SQLite store with TEXT-stored Decimal columns for exact monetary arithmetic. `/health` and `/ready` are native FastAPI routes that bypass the blocking handler pool (#3239). The dead bridge/marketplace/treasury/wallet handlers were removed in #3234 — bridge endpoints live on the wallet service, marketplace on the market service.

## Node Type

shop

## GPU Required

no

## Service

1 systemd service: `aitbc-exchange.service` (port 8106, loopback via `EXCHANGE_HOST=127.0.0.1`)

## Core Service

no

## Source

`simple_exchange/` — FastAPI wrapper + handler mixins:
- `simple_exchange/server.py` — CLI entry point (argparse → uvicorn, `--host` defaults to `127.0.0.1`)
- `simple_exchange/main.py` — FastAPI app; request adapter onto `ExchangeAPIHandler`
- `simple_exchange/db.py` — SQLite schema (TEXT monetary columns) + auto-migration
- `simple_exchange/config.py` — bridge/runtime config from env (no secrets)
- `simple_exchange/handlers/` — dispatch, auth, orders/matching, queries, nodes, settlement mixins

## Configuration

`simple_exchange/.env.example` documents the bridge variables — copy it to
`/etc/aitbc/aitbc-exchange.env` (the systemd unit loads it via
`EnvironmentFile=/etc/aitbc/%N.env`; `config.py` reads the same path as the
`BRIDGE_ENV_FILE` default). Do not put exchange variables in the shared
`blockchain.env`. The blockchain RPC endpoint is read from
`BLOCKCHAIN_RPC_BASE_URL`, falling back to the fleet-wide
`BLOCKCHAIN_RPC_URL` (#3238).

## Tests

`tests/` — pytest suite covering Decimal arithmetic, schema migration,
order matching atomicity, the FastAPI wire contract, signed-order envelopes,
readiness probes, and oracle price guards (32 modules).

## Database

SQLite at `/var/lib/aitbc/data/exchange/exchange.db` (configurable via `EXCHANGE_DATABASE_URL`).

---

*Last updated: 2026-11-28*
