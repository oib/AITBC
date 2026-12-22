# Rate Offer

> **Doc note:** This page is a **short operator summary**, not an auto-generated
> route index. For CLI usage see
> [market-rate](../cli/commands/market-rate.md) and
> [market-ratings](../cli/commands/market-ratings.md).

Rate a market offer or service after a completed job.

- **Status**: ✅
- **Release**: —

## What it does

Customers submit ratings through the coordinator:

- `POST /v1/market/offer/{service_id}/rate` — submit a score (and optional comment)
- `GET /v1/market/offer/{service_id}/ratings` — read aggregated ratings

The CLI wraps the write path with wallet signing when required:

```bash
aitbc market rate --service-id offer-1 --rating 5 --comment 'great service'
aitbc market ratings --service-id offer-1
aitbc market sync-ratings   # provider sync from coordinator
```

## Related

- [3-market](./3-market.md) — marketplace feature matrix
- Reputation CLI group: `docs/cli/commands/reputation-*.md`
