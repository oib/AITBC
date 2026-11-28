# wallet

AITBC wallet daemon — a single-chain (AITBC network) FastAPI service that
manages encrypted keys, signs transactions, verifies receipts, and runs the
bridge lanes (deposits, sell escrow, exchange settlement, withdrawals).

Runs in production as `aitbc-wallet.service` (`python -m wallet_app.main`,
loopback `:8108` by default via `WALLET_BIND_HOST`/`WALLET_BIND_PORT`).
Authoritative service doc: `docs/apps/wallet/wallet.md`.

## Surface

- **REST `/v1`** — wallets (`GET/POST /v1/wallets`, `/{id}/balance`,
  `/unlock`, `/sign`, `/send` — send requires an `Idempotency-Key` header)
  and receipts (`GET /v1/receipts/{job_id}`, `/history`).
- **JSON-RPC `POST /v1/rpc`** — `receipts.verify_latest`,
  `receipts.verify_history`, `wallet.list`, `wallet.create`, `wallet.unlock`,
  `wallet.sign`.
- **Bridge `/v1/bridge/*`** — deposit watch/verify/complete, sell quotes and
  escrow status, withdrawals (build/estimate/submit), poll controls, admin
  lists; **exchange `/v1/exchange/*`** — price feed and settlement status.
- `GET /health`, `GET /ready` probes.
- **Admin CLIs** (click, run as modules): `python -m
  wallet_app.bridge.sell_admin`, `wallet_app.bridge.withdraw_admin`,
  `wallet_app.bridge.exchange_settlement_admin`.

## Auth

`/v1/wallets*` and the bridge/exchange admin routes require the admin API
key as `X-API-Key` (`WALLET_API_KEY`, falling back to `COORDINATOR_API_KEY`;
gated by `WALLET_AUTH_ENABLED`). Receipt verification routes are not
admin-gated.

## Configuration (env)

`HOST`/`PORT` or the `WALLET_BIND_HOST`/`WALLET_BIND_PORT` override,
`WALLET_API_KEY`, `WALLET_AUTH_ENABLED`, `COORDINATOR_BASE_URL`,
`COORDINATOR_API_KEY`, `BLOCKCHAIN_RPC_URL`, `WALLET_DIR`/`AITBC_WALLET_DIR`
(keystore directory), `WALLET_IMPORT_PASSWORD` (startup auto-import of the
treasury + file wallets), `TRUSTED_RECEIPT_KEY_IDS`,
`AITBC_SPEND_POLICY_ENFORCE`, plus the `BRIDGE_*`/`ETH_*`/`EXCHANGE_*`
per-lane flags read by `bridge/`.

## Crypto

Keystore encryption is Argon2id + XChaCha20-Poly1305
(`crypto/encryption.py`); transaction signing uses ed25519 (PyNaCl).
`keystore/persistent_service.py` is the persistent keystore backing the
REST/JSON-RPC routes; `ledger_mock/sqlite_adapter.py` is the local ledger.

## Layout

`src/wallet_app/` — `main.py` (app + lifespan + probes), `api_rest.py`,
`api_jsonrpc.py`, `settings.py`, `deps.py`, `security.py`, `spend_policy.py`,
`keystore/`, `crypto/`, `receipts/`, `ledger_mock/`, `bridge/` (deposit
watcher, price feed, sell-escrow lane, exchange-settlement lane, withdraw
lane, admin CLIs).

## Install

This package declares its runtime dependencies in `pyproject.toml`, but the
supported deployment is the repo venv: the unit runs
`/opt/aitbc/venv/bin/python -m wallet_app.main` with `PYTHONPATH` covering
`apps/wallet/src` and `packages/py/*/src`. See `docs/apps/wallet/wallet.md`
for local run instructions.
