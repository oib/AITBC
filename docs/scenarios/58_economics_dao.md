# Economics & OpenClaw DAO Parameter Proposals

**Level**: Intermediate
**Prerequisites**: Scenario 01 Wallet Basics
**Estimated Time**: 15 minutes
**Last Updated**: 2026-12-03
**Version**: 1.1

**Legs**: 4

## Navigation Path

[Documentation Home](../README.md) > [Agent Scenarios](./README.md) > *You are here*

breadcrumb: Home > Scenarios > Economics & OpenClaw DAO

---

## See Also

- **Previous Scenario**: [Coin Requests](./57_coin_requests.md)
- **Feature Documentation**: `cli/aitbc_cli/commands/economics.py`

---

## Scenario Overview

> **Live vs. simulated:** `propose`, `vote`, and `status` are **live** — they
> hit the coordinator's `/v1/economic-proposals` API and require stored
> credentials (`aitbc auth login`) or an API key; unauthenticated calls 401.
> They fall back to `status: simulated` output **only** when no coordinator
> client is configured. `market`, `model`, and `distributed` are **live
> probes** — they query the market service, exchange order book, coordinator
> API and chain RPC, return `status: live` with a per-source `sources` map
> (unreachable sources are named, not simulated), and abort when no source
> answers at all.

This scenario covers reading and steering economic parameters through the
OpenClaw DAO proposal flow.

### Use Case

The operator wants to lower `tx_fee` from `0.001` to `0.0005` AIT; the change
goes through a DAO parameter proposal and a vote.

### What You'll Learn

- How to submit an economic-parameter proposal (`propose`)
- How to vote on a proposal (`vote`)
- How to check proposal status (`status`)
- Which economics commands probe live fleet services (`market`, `model`,
  `distributed`) and which fall back to simulated output only without a
  coordinator client (`propose`, `vote`, `status`)

---

## Prerequisites

- Stored credentials (`aitbc auth login`) or a coordinator API key for
  `propose`/`vote`/`status` — the endpoint is auth-gated.

---

## Steps

### 1. Submit a proposal (auth required)

```bash
aitbc economics propose \
  --parameter tx_fee --current 0.001 --proposed 0.0005 \
  --unit AIT --proposer-id operator-1
```

Posts to the coordinator's `/v1/economic-proposals`; without credentials it
fails closed with `401 Unauthorized` (verified live).

### 2. Vote on the proposal

```bash
aitbc economics vote --proposal-id <id> --vote for
aitbc economics vote --proposal-id <id> --vote against --voting-power 2.0
```

`--vote` accepts `for`, `against`, or `abstain`; `--voting-power` is optional.

### 3. Check status

```bash
aitbc economics status --proposal-id <id>
```

### 4. Live fleet probes (no state change)

```bash
aitbc economics market            # market analysis — status: live
aitbc economics model             # economic model over live offers/prices
aitbc economics distributed       # distributed service status aggregation
```

These are read-only probes of the running fleet, not simulations: each
returns `status: live` plus a `sources` map naming every probed service
(`market_offers`, `exchange_orderbook`, `blockchain`, `coordinator_api`,
`oracle_prices`) and whether it answered. A partially reachable fleet still
returns data with `warnings`; a fully unreachable one aborts rather than
printing a fabricated table.

---

## Verification

- `status --proposal-id` reflects the proposal and its vote tally.

## Troubleshooting

- `401 Unauthorized` on `propose`/`vote`/`status` — run `aitbc auth login` or
  pass a coordinator API key.
- `400 voter has no voting power` on `vote` — the caller's coordinator
  governance profile carries no power yet; `--voting-power` is ignored by
  design (weight always comes from the profile). Coordinator DAO weight is
  admin-granted or delegated — it is NOT `aitbc governance stake`, which
  backs the separate on-chain governance service. An admin runs
  `aitbc governance profile power --profile-id <id> --voting-power N`
  (profile id via `aitbc governance profile show --user-id <sub>`), or a
  powered profile delegates via `aitbc governance profile delegate`; then
  vote again — the rejected vote does not consume the caller's one vote.
