# Match Request

> **Doc note:** This page is a **short operator summary**, not an auto-generated
> route index. For CLI usage see
> [market-match](../cli/commands/market-match.md); for market overview see
> [3-market](./3-market.md).

Match a compute request to the best GPU offer (price-time priority).

- **Status**: ✅
- **Release**: v0.6.6

## What it does

`aitbc market match` queries the blockchain RPC (and falls back to the hub) for
`GET /rpc/transactions/market/match`, returning purchasable GPU market matches
filtered for listings that include service type, model, or price. It supports
`--output json` for machine-readable output.

Coordinator HTTP `POST /v1/market/match` exists for API clients; the CLI path
above is what operators use for price discovery on the fleet.

## Related

- CLI: `aitbc market match` — [market-match](../cli/commands/market-match.md)
- Edge compute requests: `docs/features/submit-compute-request.md`,
  `docs/features/list-compute-requests.md`
