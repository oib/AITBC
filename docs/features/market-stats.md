# Market Stats

> **Doc note:** This page is a **short operator summary**, not an auto-generated
> route index. Summary counters are HTTP-first; use bridge status CLIs for
> operator smoke checks.

Get aggregate marketplace and exchange statistics.

- **Status**: ✅
- **Release**: —

## What it does

```bash
aitbc market exchange status
aitbc market exchange price
```

Primary HTTP routes:

| Surface | Route | Role |
|---------|-------|------|
| Market | `GET /v1/market/stats` | Coordinator market summary |
| Trading | `GET /v1/exchange/market-stats` | Exchange compat router |
| Blockchain RPC | `GET /rpc/ai/stats` | AI service counters |

For richer analytics dashboards see [market-analytics](./market-analytics.md)
(HTTP `GET /v1/market/analytics` on the market service).

## Related

- [3-market](./3-market.md) — Core Market section
- [7-trading](./7-trading.md) — exchange stats row
- CLI: [market-exchange-status](../cli/commands/market-exchange-status.md)
