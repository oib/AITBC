# aitbc-trading

Inter-chain trading, offer sync/subscription, and exchange-compatibility API for the AITBC network.

## What it does

- **Inter-chain trades** — create, match, and settle trades that span chains (`routers/inter_chain.py`, `services/inter_chain_service.py`, `services/matching_engine.py`)
- **Offer sync & subscriptions** — pulls provider offers from peer islands, tracks leases, and fans out offer events over WebSocket (`services/offer_sync_service.py`, `offer_subscription_service.py`, `lease_tracker.py`, `routers/subscriptions.py`, `routers/offers.py`)
- **Exchange-compat API** — drop-in endpoints for external exchange clients (`routers/exchange_compat.py`, `domain/exchange_payment.py`)
- **Legacy trading + transactions** — order/trade endpoints kept for older clients (`routers/legacy_trading.py`, `routers/transactions.py`)
- **Settlement** — payment/settlement recording against the chain (`routers/settlement.py`, `clients/blockchain.py`, `clients/bridge.py`)

## Deployment

- systemd unit: `aitbc-trading.service` (loopback bind via `TRADING_BIND_HOST`)
- Runs on **all five hosts** (hub, hub1, node0, node1, node2)
- Storage: SQLite via alembic migrations (`alembic/versions/`); URL resolved by `aitbc_shared` `DatabaseConfig` (`DATABASE_URL`/`DATABASE_ADAPTER` env pair)
- Auth: `require_trading_api_key` on write routes; reads are open

## Layout

```
src/trading_service/
├── main.py               # FastAPI app + uvicorn entry
├── config.py             # TradingConfig (ServiceSettings)
├── storage.py            # async engine/session
├── dependencies.py       # API-key + webhook signature deps
├── domain/               # trading, inter_chain, exchange_payment models
├── routers/              # system, legacy_trading, transactions,
│                         #   exchange_compat, inter_chain, offers,
│                         #   subscriptions, settlement
└── services/             # trading_service, matching_engine,
                          #   offer_sync/subscription/search/notification,
                          #   lease_tracker, chain_discovery, gossip_client
```

## Tests

```bash
cd /opt/aitbc
pytest apps/trading/tests/
```
