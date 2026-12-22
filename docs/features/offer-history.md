# Offer History

> **Doc note:** This page is a **short operator summary**, not an auto-generated
> route index. Per-offer history is HTTP on the market service; providers list
> live offers via CLI.

Get state transitions and booking history for a market offer.

- **Status**: ✅
- **Release**: —

## What it does

```bash
aitbc market offer-list --output json
aitbc market status --order-id <order_id>
```

Offer lifecycle history is served at
`GET /v1/market/offers/{offer_id}/history` on the **market** service.
Cross-chain trade history is separate:
`GET /v1/trading/inter-chain/history` on trading.

Coordinator `GET /v1/jobs/history` covers AI job timelines, not GPU offer FSM
rows.

## Related

- [3-market](./3-market.md) — Core Market section (Offer History row)
- CLI: [market-offer-list](../cli/commands/market-offer-list.md),
  [market-status](../cli/commands/market-status.md)
