# Dynamic Pricing

> **Doc note:** This page is a **short operator summary**, not an auto-generated
> route index. Operator flows use market discovery CLIs; pricing math is on the
> market/coordinator HTTP APIs.

Apply dynamic pricing strategies when publishing or repricing GPU offers.

- **Status**: ✅
- **Release**: —

## What it does

```bash
aitbc market match
aitbc market offer-list
```

The live calculation endpoint is `POST /v1/market/dynamic-pricing` on the
**market** service (coordinator context). Governance-approved parameter
changes land via [apply-parameters](./apply-parameters.md).

The coordinator `optimize-pricing` routes under
`/v1/global-market-integration/...` are defined in code but **not mounted** in
`main.py` today (404 if called).

## Related

- [3-market](./3-market.md) — Core Market section (Dynamic Pricing row)
- CLI: [market-match](../cli/commands/market-match.md),
  [market-offer](../cli/commands/market-offer.md)
