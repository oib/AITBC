# Get Ratings

> **Doc note:** This page is a **short operator summary**, not an auto-generated
> route index. For CLI usage see
> [market-ratings](../cli/commands/market-ratings.md).

Read aggregated ratings for a market offer or service.

- **Status**: ✅
- **Release**: —

## What it does

```bash
aitbc market ratings --service-id <offer_or_service_id>
```

The market service exposes
`GET /v1/market/offer/{service_id}/ratings`; providers sync on-chain copies
with `aitbc market sync-ratings` (see [rate-offer](./rate-offer.md)).

## Related

- [3-market](./3-market.md) — Ratings & Reputation section
- CLI: [market-rate](../cli/commands/market-rate.md),
  [market-sync-ratings](../cli/commands/market-sync-ratings.md)
