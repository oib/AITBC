# Bridge RPC Input Validation

**Level**: Intermediate
**Prerequisites**: [Scenario 21 Service Startup & Connectivity](./21_service_startup_connectivity.md)
**Estimated Time**: 10 minutes
**Last Updated**: 2026-08-21
**Version**: 1.4

**Legs**: 17

## Navigation Path

[Documentation Home](../README.md) > [Agent Scenarios](./README.md) > *You are here*

breadcrumb: Home > Scenarios > Bridge RPC Input Validation

---

## See Also

- **Previous Scenario**: [Scenario 21 Service Startup & Connectivity](./21_service_startup_connectivity.md)
- **Next Scenario**: [Scenario 23 Mempool Eviction Order](./23_mempool_eviction_order.md)
- **Feature Documentation**: [Bridge Security Audit](../archive/releases/AUDIT.md)

---

## Scenario Overview

> **Operator play:** This scenario is an operator-driven validation of a production hardening item, not a bug-ticket reproduction. The A/B task ids in the text are change-log cross-references.

Bridge lock/confirm requests with empty chains, zero amounts, or missing signatures must fail closed. The blockchain RPC returns HTTP 422 (Pydantic). Drive those checks through `aitbc bridge`, which posts to `/rpc/bridge/*` via `BridgeClient`.

This is the bridge RPC input validation operator play (B13).

### Use Case

An operator or customer CLI must not be able to submit a malformed lock. Structured errors should come back through the CLI, not a silent 200.

### What You'll Learn

- How to check bridge health with `aitbc bridge health`
- How `aitbc bridge lock` / `confirm` reject invalid input
- How the bridge rejects same-chain locks and amount limits
- How `aitbc bridge unlock` enforces a refund delay
- How pending/status queries work when the RPC is up

---

## Prerequisites

### Tools Required

- AITBC CLI (`aitbc`) installed and on `$PATH`

### Setup Required

- Blockchain RPC reachable (default `http://localhost:8202/rpc`, which maps to `/rpc/bridge/...`)

---

## Step-by-Step Workflow

The CLI default `--rpc-url` is `http://localhost:8202/rpc`. Override it when talking to a remote hub RPC.

> **Replay-guard note:** the `bridge lock` examples below pass `--signature`
> without `--issued-at`/`--nonce` (the legacy six-field form). The CLI prints
> an "old-form signed body" warning before submitting; nodes running with
> `BRIDGE_LOCK_REQUIRE_REPLAY_GUARD=true` refuse that form with HTTP 400.
> For a replay-guard-safe lock, sign the eight-field dict
> (`source_chain`, `target_chain`, `sender`, `recipient`, `amount`,
> `asset`, `issued_at`, `nonce`) and pass `--issued-at`/`--nonce`
> together — or use `--wallet-name`, which generates both fields itself.

### Step 1: Health

```bash
aitbc bridge health
```

**Expected output:** `success: true`, `status: healthy`, `bridge_initialized: true`.

### Step 2: Reject a zero-amount lock

```bash
aitbc bridge lock \
  --target-chain chain2 \
  --sender 0xabc \
  --recipient 0xdef \
  --amount 0 \
  --signature 0x123
```

**Expected output:** CLI abort. Underlying RPC is HTTP 422 (`amount` must be greater than 0).

### Step 3: Reject an empty target chain

```bash
aitbc bridge lock \
  --target-chain "" \
  --sender 0xabc \
  --recipient 0xdef \
  --amount 10 \
  --signature 0x123
```

**Expected output:** CLI abort / Click usage error or HTTP 422 `string_too_short` on `target_chain`.

### Step 4: Reject confirm with an empty transfer id

`aitbc bridge confirm` requires `--transfer-id`, `--confirmer`, `--signature`, and a `--proof-file`. An empty transfer id or empty proof file must fail:

```bash
printf '%s\n' '{}' > /tmp/empty-bridge-proof.json
aitbc bridge confirm \
  --transfer-id "" \
  --confirmer 0xabc \
  --signature 0x123 \
  --proof-file /tmp/empty-bridge-proof.json
```

**Expected output:** CLI abort (empty `--transfer-id` and/or 422 from the RPC).

### Step 5: Reject a same-chain lock

```bash
aitbc bridge lock   --target-chain ait-localnet   --sender 0xabc   --recipient 0xdef   --amount 10   --signature 0x123
```

**Expected output:** HTTP 400 with `Source and target chain must be different`.

### Step 6: Enforce maximum lock amount

**Precondition — this leg is only playable on a cap-configured node.**
The `exceeds bridge max lock amount` refusal exists only when the node
runs with a **positive** `BRIDGE_MAX_LOCK_AMOUNT` (the production fleet
sets `36000000000` = 1,000 AIT). The default `0` means *unlimited* in
development/test — `_enforce_lock_cap` returns before any amount
comparison, so on a cap-less node (the sandbox default) the same command
falls through to the later gates and answers `Insufficient balance` or
`Sender account not found` instead. The cap gate runs inside
`initiate_transfer` *before* the balance check, so once the cap is
configured the over-cap refusal fires regardless of wallet funding. On a
**production** node with the cap unset the intake fail-closes earlier
with a different message (`Bridge locks refused: BRIDGE_MAX_LOCK_AMOUNT
is unset or 0`). To replay this step, provision a node/env with
`BRIDGE_MAX_LOCK_AMOUNT=<positive>` first; `bridge security-status`
(step 8) prints the configured value.

If the node is configured with a `bridge_max_lock_amount`, a larger lock is rejected. On a replay-guard node the lock must carry a real signature — the legacy `--signature 0x123` form is refused with `Bridge locks require a replay-guarded signature` *before* the cap check runs, so this step signs via `--wallet-name` (which generates `issued_at`/`nonce` itself). `--sender` is still required and must be the signing wallet's own address; the cap refusal fires before the balance check, so the wallet needs no funds:

```bash
aitbc bridge lock   --target-chain chain2   --sender <user1-address>   --recipient 0xdef   --amount 9999999999999   --wallet-name user1
```

**Expected output:** HTTP 400 with `Amount ... exceeds bridge max lock amount ...` (when the max is set and the amount exceeds it). On a cap-less dev/test node the same command instead answers `Insufficient balance`/`Sender account not found` — the documented refusal is unreachable there.

### Step 7: Refund delay

After a successful lock, an immediate refund is rejected while the lock is
still unsealed — HTTP 400 `Lock ... not yet sealed (height unsealed) -
refund refused; retry after the lock seals` (~1 minute on the sandbox).
Once sealed, a *further* immediate refund is rejected only when the node
has `bridge_refund_delay_seconds > 0` (the sandbox runs with `0`, so the
delay error below does not appear there):

```bash
aitbc bridge unlock   --transfer-id <transfer-id>   --sender 0xabc   --signature 0x123
```

**Expected output (delay configured):** HTTP 400 with `Refund not allowed yet: ...s since lock, minimum delay is ...s`. **Expected output (delay = 0, lock sealed):** the unlock is accepted and the transfer is refunded.

### Step 8: List pending transfers (valid read path)

```bash
aitbc bridge pending
aitbc bridge security-status
```

**Expected output:** a (possibly empty) pending list and a security-status payload. Multi-sig may report disabled — that matches current production defaults (see DESIGN_CYCLE.md). The health/status output also shows `bridge_refund_delay_seconds` and `bridge_max_lock_amount`.

---


---

<!-- PLAY3 coverage extension: uncovered CLI leaves folded into this scenario (issue #438) -->

### Step 9: Bridge balance on a chain

Reads the bridge contract balance on a chain.

```bash
aitbc bridge balance --chain-id ait-mainnet
```

### Step 10: List bridge deposits

Lists recorded bridge deposit ledger rows.

```bash
aitbc bridge deposits --limit 10
```

### Step 11: Bridge oracle status

Reads the bridge oracle's reported state.

```bash
aitbc bridge oracle-status
```

### Step 12: Generate a transfer proof

Builds the merkle proof for a transfer.

```bash
aitbc bridge proof --transfer-id 42 --output /tmp/proof.json
```

### Step 13: Attest a header

`aitbc bridge attest --private-key 0xKey` is signs a bridge header attestation — validator key operation.

### Step 14: Ingest a source header

`aitbc bridge ingest-header --height 100` is ingests/re-signs a source-chain header — validator operation.

### Step 15: Register a bridge validator

`aitbc bridge register-validator --chain-id ait-mainnet --address 0xV --public-key 0xP --private-key 0xK` is registers a validator on the bridge contract — validator key operation.

### Step 16: Sign a stored proof

`aitbc bridge sign-proof --proof-file /tmp/proof.json --private-key 0xK` is signs a proof with a private key — key operation.

### Step 17: Store a signed header

`aitbc bridge store-header --proof-file /tmp/proof.json --admin-private-key 0xK` is writes a signed header via the admin key — key operation.

---

## Expected Outcomes

After completing this scenario, you should be able to:

- Confirm bridge health through `aitbc bridge health`
- Prove malformed lock/confirm attempts fail closed
- Prove same-chain and over-limit locks fail closed
- Prove immediate refunds are delayed when configured
- Inspect pending transfers without crafting raw HTTP

---

## Validation

If you need to see the raw 422 body (not the play):

```bash
# validation only — the play is aitbc bridge lock
aitbc bridge health --rpc-url http://127.0.0.1:8202/rpc
```

---

## Related Resources

- [Bridge Security Audit](../archive/releases/AUDIT.md)
- [Next Scenario: Mempool Eviction Order](./23_mempool_eviction_order.md)

---

*Last updated: 2026-08-21*
*Version: 1.3*
