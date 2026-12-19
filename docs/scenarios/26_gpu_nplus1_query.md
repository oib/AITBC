# GPU Market N+1 Query Fix

**Level**: Intermediate
**Prerequisites**: [Scenario 25 Job Submission with Payment Failure](./25_job_payment_failure.md)
**Estimated Time**: 10 minutes
**Last Updated**: 2026-12-19
**Version**: 1.4

**Legs**: 3

## Navigation Path

[Documentation Home](../README.md) > [Agent Scenarios](./README.md) > *You are here*

breadcrumb: Home > Scenarios > GPU Market N+1 Query Fix

---

## See Also

- **Previous Scenario**: [Scenario 25 Job Submission with Payment Failure](./25_job_payment_failure.md)
- **Next Scenario**: [Scenario 27 CLI Commands](./27_cli_commands.md)

---

## Scenario Overview

> **Operator play:** This scenario is an operator-driven validation of a production hardening item, not a bug-ticket reproduction. The A/B task ids in the text are change-log cross-references.

Listing market orders used to `session.get()` each GPU (N+1). B14 batch-fetches with `WHERE id IN (...)`. Operators hit that code by listing GPU hardware and market offers through `aitbc gpu` and `aitbc market`.

### Use Case

A shop with many GPU bookings must list offers/orders without one SQL round-trip per row.

### What You'll Learn

- How to list local GPUs with `aitbc gpu list-gpus`
- How to list live software offers with `aitbc market list`
- How to confirm the batch-fetch is still in source (validation)

---

## Prerequisites

### Tools Required

- AITBC CLI (`aitbc`) installed and on `$PATH`

### Setup Required

- Shop GPU service (8101) and hub market reachable via CLI config

---

## Step-by-Step Workflow

### Step 1: Local GPU inventory

```bash
aitbc gpu discover
aitbc gpu list-gpus
```

**Expected output:** nvidia-smi-backed discovery and the registered GPU list. No island credentials required.

### Step 2: Market offers (the list path customers actually use)

```bash
aitbc market list
aitbc market list --service-type ollama
```

**Expected output:** offer rows (or an empty table). This is the live shop→hub offer path, not `curl /v1/market/orders`.

### Step 3: Optional — publish an offer if the list is empty

`market offer` publishes as the resolved **market wallet**: the `market`
group's `--wallet`/`--wallet-path`, then `SHOP_WALLET_ADDRESS`, then the
configured default. That wallet's address becomes the offer's
`provider_address`, and the market-service registry binds the offer to
that provider — publish with the provider wallet consistently (the same
wallet the node/miner uses for its offers). Re-publishing the same offer
from a different wallet is refused with HTTP 403 `belongs to provider
0x…`; if the registry write is refused the command prints
`market-registration: FAILED` and exits non-zero even though the
on-chain listing landed.

```bash
aitbc market --wallet <provider-wallet> offer --service-type ollama --model-or-variant llama3.2:3b --price 0.001 --unit per_1k_tokens --gpu-device 0
aitbc market list --service-type ollama
```

**Expected output:** a `GPU_MARKET` submission, then the offer visible in `list`. File-ownership issues with island credentials are documented in scenario 34.

---

## Expected Outcomes

After completing this scenario, you should be able to:

- Inventory GPUs and market offers entirely through `aitbc`
- Distinguish `aitbc gpu` (local hardware) from `aitbc market` (software+GPU bundles)

---

## Validation

Confirm B14 is still in the coordinator source (additional validation):

```bash
cd /opt/aitbc && PYTHONPATH=apps/coordinator-api/src ./venv/bin/python -c "
import inspect
from coordinator_api.contexts.market.routers.market_gpu import list_orders
source = inspect.getsource(list_orders)
assert 'gpu_map' in source
assert '.in_(' in source or 'in_(' in source
print('PASS: B14 N+1 fix verified')
"
```

---

## Related Resources

- [Next Scenario: CLI Commands](./27_cli_commands.md)

---

*Last updated: 2026-12-19 (market offer provider-wallet rule)*
*Version: 1.4*
