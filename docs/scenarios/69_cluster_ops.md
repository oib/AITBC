# Cluster Ops

**Level**: Beginner
**Prerequisites**: Scenario 61 Node Mesh Management
**Estimated Time**: 5 minutes
**Last Updated**: 2026-12-21
**Version**: 1.0

**Legs**: 1

## Navigation Path

[Documentation Home](../README.md) > [Agent Scenarios](./README.md) > *You are here*

breadcrumb: Home > Scenarios > Cluster Ops

---

## See Also

- **Previous Scenario**: [RPC Performance](./68_rpc_performance.md)
- **Next Scenario**: [Script Runner](./70_script_runner.md)
- **Feature Documentation**: `cli/aitbc_cli/commands/cluster.py`

---

## Scenario Overview

> **Static placeholder:** the three `aitbc cluster` leaves do **not** query
> a cluster service (none is deployed). `status` prints an explicit
> static-placeholder result (`cluster_health: unknown`,
> `live_fleet_membership: False`) and `sync`/`balance` refuse with
> "not implemented" (exit 1). Do not read fleet state into any of it; for
> real state use `aitbc network status` / `aitbc network peers`.

This scenario covers `aitbc cluster status`, `cluster sync`, and
`cluster balance`.

### Use Case

Placeholder surface for multi-node cluster health, re-sync, and shard
rebalancing. The play documents what the CLI prints today so operators are
not misled by the stub values.

### What You'll Learn

- The three cluster leaves and their placeholder / not-implemented output
- Why `cluster status` does not reflect the real fleet

---

## Prerequisites

- `aitbc` on `$PATH`; no service required (commands cannot fail on network)

---

## Steps

### 1. Status, sync, balance

```bash
aitbc cluster status
aitbc --output json cluster status
aitbc cluster sync
aitbc cluster balance
```

**Expected output (static placeholder, replayed 21 Dec on the `test` hub):**
```
No cluster service is deployed — this is a static placeholder, not live fleet state
Cluster Status (Static — No Live Backend)
  cluster_health: unknown
  scope: static-placeholder
  live_fleet_membership: False
  detail: aitbc cluster has no live backend. For this node's real peer view
          use 'aitbc network status' / 'aitbc network peers'.
```
`--output json cluster status` prints the same four fields as JSON (exit 0).
`cluster sync` and `cluster balance` each print `Cluster sync is not
implemented: no cluster service is deployed` (respectively `Cluster
balance ...`) and **exit 1**. For real node state use `aitbc node list` /
`aitbc node chains` (scenario 61).

---

## Cost Table

| Step | Spend |
|---|---|
| Entire scenario | 0 AIT |

---

## Verification

- Output matches the static-placeholder block above (status exit 0; sync and
  balance exit 1); any divergence means a backend landed and this scenario
  needs updating.

## Troubleshooting

- None — these commands do not reach the network.
