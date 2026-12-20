# Operations Admin (Deprecated Command Surface)

**Level**: Intermediate
**Prerequisites**: Scenario 07 AI Job Submission, Scenario 17 Governance Voting
**Estimated Time**: 15 minutes
**Last Updated**: 2026-12-20
**Version**: 1.1

**Legs**: 3

## Navigation Path

[Documentation Home](../README.md) > [Agent Scenarios](./README.md) > *You are here*

breadcrumb: Home > Scenarios > Operations Admin

---

## See Also

- **Previous Scenario**: [CLI Configuration](./63_cli_configuration.md)
- **Next Scenario**: [Simulate Workloads](./65_simulate_workloads.md)
- **Feature Documentation**: `cli/aitbc_cli/commands/operations.py`

---

## Scenario Overview

> **Deprecated surface:** `aitbc operations` is a legacy/umbrella group kept
> for backward compatibility. `operations governance` is registered as
> deprecated/hidden — the live governance path is `aitbc governance`
> (scenario 17), the live AI path is `aitbc ai` (scenario 07), and agent
> management is `aitbc agent` (scenario 10). This play documents the legacy
> leaves so coverage is complete; prefer the modern groups for real work.

This scenario inventories the `aitbc operations` group: agent registry
admin, AI job submission/cancellation, and the governance voting/staking
leaves that predate the dedicated `aitbc governance` group.

### Use Case

An old runbook or third-party script still calls `aitbc operations …`; the
operator needs to know what each leaf does and which modern command
replaces it.

### What You'll Learn

- `operations agent` — a flat agent registry (`register`, `list`,
  `deregister`, `message`)
- `operations governance` — proposal, vote, stake, execute, get-proposal

(The `operations ai` subgroup was removed entirely — AI jobs live under
`aitbc ai submit` / `aitbc ai status` / `aitbc ai cancel`.)

---

## Prerequisites

- A reachable blockchain RPC (`--rpc-url`, default `8202`) for the
  governance and agent-message leaves
- A funded wallet for any write step (integer units)

---

## Steps

### 1. Agent registry

```bash
aitbc operations agent list
aitbc operations agent list --status active --format json
```

**Writes — need the operator's line:**

```bash
aitbc agent-comm register --agent-id agent-1 --name 'Agent One' --chain-id <chain-id> \
    --endpoint http://<node>:<port> --agent-type worker --wallet <wallet>
aitbc operations agent deregister --agent-id agent-1
aitbc operations agent message    --agent 0x<agent-address> --message 'hello' --wallet default
```

`operations agent register` is a dead leaf: it cannot send the
`agent_type` the registry schema requires (fixed CLI-side in #4739, but
the route additionally demands `identity_address`+`identity_proof` under
the default `AGENT_MSG_SIGNATURE_MODE=enforce`, and this command has no
signing path). Use `aitbc agent-comm register` — it binds the wallet
identity and lands the agent `active`. `agent-comm list` shows it.

`agent message` signs and submits an on-chain message — a real transaction.
Modern replacement: `aitbc agent` / `aitbc agent-msg`.

### 2. Governance (deprecated surface)

```bash
aitbc operations governance get-proposal --proposal-id prop-1
aitbc operations governance voting-power --address 0x<addr>    # played in 17 via live group
```

**Writes — need the operator's line:**

```bash
aitbc operations governance proposal --proposal-id prop-2 --title 'Param change' \
    --description '…' --category general --wallet default --voting-days 7
aitbc operations governance vote   --proposal-id prop-1 --vote for --wallet default --voting-power 1
aitbc operations governance stake  --address 0x<addr> --amount 36000000 --lock-days 30 --wallet <wallet>   # integer units; service record only
aitbc operations governance execute --proposal-id prop-1
aitbc operations governance delegate --delegator 0x<a> --delegate 0x<b> --amount 36000000 --wallet <delegator-wallet>   # integer units
```

`stake`/`delegate` record service-side voting power (no on-chain lock,
no tx hash — for a real wallet-signed on-chain stake use `aitbc stake`);
`execute` applies a passed proposal. Modern replacement:
`aitbc governance` (scenario 17).

---

## Live leaf status (re-verified 20 Dec, test hub @ `7a3f0a03e` — identical to main `5c41385571` on this surface)

The deprecated surface parses everywhere. Per-leaf reality on the test
hub, replayed leaf-by-leaf (earlier sweep 21 Nov @ `dc162a63f`
superseded; #4948):

| Leaf | Live result |
|---|---|
| `operations agent list` | **live** — rc=0. The CLI now sends `auth_headers` (the #2363-family fix), so `/v1/agents/discover` answers with the registry — replay returned `aitbc-test-shop-executor: active - worker`. The old 401 is gone. |
| `operations agent register` | **403** — `identity_address and identity_proof are required when AGENT_MSG_SIGNATURE_MODE=enforce`; the command has no signing path for the required fields. Dead leaf (was 422). Use `aitbc agent-comm register`. |
| `operations agent deregister` | **404** — `/v1/agents/{id}/deregister` does not exist on agent-coordinator (#4947). Dead leaf. |
| `operations agent message` | **live (spend)** — builds a zero-value `MESSAGE` tx, secp256k1-signed via the shared `transactions send` path (#4927), submits to `/rpc/transaction`; player-verified seal 20 Dec. Chain fee only. |
| `operations ai *` | **removed** — the whole `ai` subgroup was deleted; the leaves no longer parse. AI jobs live on coordinator-api via `aitbc ai submit` / `status` / `cancel`. |
| `operations governance get-proposal` | **404 `Proposal not found`** — `/rpc/governance/proposal/{id}` exists now; the 404 is the not-found answer for an unknown id, not a missing route. |
| `operations governance proposal` / `vote` / `execute` | **403 `missing or invalid API key`** — the `/rpc/governance/*` routes exist but demand an API key the deprecated CLI never sends; the attached wallet signature is not sufficient. Dead leaves. |
| `operations governance stake` / `delegate` | **403 `caller signature required` when unsigned** — the governance service (:8105) demands a caller signature. With `--wallet` matching `--address`/`--delegator` they DO land service-side voting-power records (verified live: both returned records for a 1-unit amount) — service records only, no on-chain lock, no tx hash. |
| `operations governance voting-power` | **live** — still the confirmed-working read. |

Bottom line: `agent list`, `agent message` (spend), `governance
voting-power`, and wallet-signed `stake`/`delegate` work; `register`,
`deregister`, and the three `/rpc/governance/*` writes are dead leaves.
Prefer the modern groups for everything else.

---

## Cost Table

| Step | Spend |
|---|---|
| `agent list`, `get-proposal`, `voting-power` | 0 AIT |
| `agent message` | chain fee — seals a zero-value `MESSAGE` tx |
| `governance stake` / `delegate` (signed) | service record only — no on-chain lock |
| `proposal`, `vote`, `execute`, `register`, `deregister` | 0 — refused 403/404 before any chain effect |

---

## Verification

- Each legacy leaf's output matches the corresponding modern group
  (`operations agent list` ≈ `aitbc agent list`).
- Deprecated commands still parse — the group must not break until removal.

## Troubleshooting

- Prefer `aitbc governance`/`aitbc ai`/`aitbc agent`; the operations
  surface is kept only so existing scripts keep working.
