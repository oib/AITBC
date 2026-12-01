# Exchange Integration

## Status

⚠️ **Not a standalone service.** There is no `apps/exchange-integration`
directory in this repository — this document previously described a
blockchain-connector / data-feed / webhook service that was never shipped.

The functionality this page covered is provided by existing components:

- **Bridge endpoints** (ETH → AIT deposit/withdraw/status, cross-chain
  rates) — served by the wallet service at `/v1/bridge/*` (nginx routes that
  prefix there, not to the exchange), monitored by `apps/bridge-monitor`.
  The exchange service itself no longer carries bridge handlers — its dead
  `/v1/bridge/*` and `/v1/cross-chain/rates` copies were removed in #3234.
  See [Exchange](./exchange.md).
- **Bridge monitoring** — `apps/bridge-monitor` (`aitbc-bridge-monitor`
  systemd unit, hub node) watches cross-chain bridge health, liquidity, and
  transaction status.
- **Exchange CLI** — `aitbc exchange` (`cli/aitbc_cli/commands/exchange/`)
  provides operator-facing exchange commands.

## What does not exist

The following were documented here but have no implementation — do not rely
on them:

- `POST /api/v1/integration/blockchain/sync`
- `POST /api/v1/integration/feeds/subscribe`,
  `GET /api/v1/integration/feeds/{feed_id}/data`
- `POST /api/v1/integration/webhooks`,
  `POST /api/v1/integration/webhooks/process`
- `GET /api/v1/integration/blockchain/status`
- `EXTERNAL_EXCHANGE_API_KEY`, `WEBHOOK_SECRET`, `SYNC_INTERVAL` env vars

If a webhook/data-feed integration layer is added in the future, this page
should be rewritten against its real implementation.

## Related

- [Exchange](./exchange.md) — the `aitbc-exchange` service (port 8106)
- [Trading engine](./trading-engine.md) — `apps/trading`
