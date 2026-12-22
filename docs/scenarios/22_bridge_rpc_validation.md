# Bridge RPC Input Validation

**Level**: Intermediate
**Prerequisites**: [Scenario 21 Service Startup & Connectivity](./21_service_startup_connectivity.md)
**Estimated Time**: 10 minutes
**Last Updated**: 2026-12-20
**Version**: 1.5

**Legs**: 17

## Navigation Path

[Documentation Home](../README.md) > [Agent Scenarios](./README.md) > *You are here*

breadcrumb: Home > Scenarios > Bridge RPC Input Validation

---

## See Also

- **Previous Scenario**: [Scenario 21 Service Startup & Connectivity](./21_service_startup_connectivity.md)
- **Next Scenario**: [Scenario 23 Mempool Eviction Order](./23_mempool_eviction_order.md)
- **Feature Documentation**: [Bridge threat model](../architecture/bridge-threat-model.md)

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

> **Lock seal timing:** a `bridge lock` does NOT gossip to peer
> validators — its authority lives in `bridge_signature`, which the
> gossip admission policy refuses (`missing_signature`), so the lock sits
> in the *submitting node's* mempool and seals only when that node
> produces a block. On a multi-validator mesh expect up to
> (validators − 1) proposal turns — ~3 minutes on the 4-validator test
> mesh (~1 minute per turn), not "~1 block". `bridge unlock` answers
> `not yet sealed` and `bridge proof` 404s until then; `bridge pending`
> shows the transfer leave `pending` once it seals.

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

**Expected output:** HTTP 422 — `target_chain: String should have at
least 1 character` (pydantic `string_too_short`). Schema validation
fires before the replay-guard check, so the `--signature 0x123` legacy
form's "refuse it with 400" warning does not apply to this leg — the
empty `target_chain` never reaches the signature gate.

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

The target must be the node's **own** chain id — on the sandbox mesh that is
`aitbc-test-1` (substitute your node's `chain_id`). Like step 6, the
replay-guard refuses the legacy `--signature` form before the same-chain
check runs, so sign via `--wallet-name`:

```bash
aitbc bridge lock   --target-chain aitbc-test-1   --sender <user1-address>   --recipient 0xdef   --amount 10   --wallet-name user1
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

If the node is configured with a `bridge_max_lock_amount`, a larger lock is rejected. Three gates run before the cap check, in order: replay-guard signature, `_enforce_supported_target` (target must be in the node's `bridge_supported_chains` — on the sandbox mesh the allowed set is `['aitbc-test-1', 'aitbc-test-island-1']`, so `aitbc-test-island-1` is the foreign target), then same-chain. `chain2` is refused at the supported-target gate before the cap check ever runs, so this step targets `aitbc-test-island-1`. On a replay-guard node the lock must carry a real signature — the legacy `--signature 0x123` form is refused with `Bridge locks require a replay-guarded signature` *before* the cap check runs, so this step signs via `--wallet-name` (which generates `issued_at`/`nonce` itself). `--sender` is still required and must be the signing wallet's own address; the cap refusal fires before the balance check, so the wallet needs no funds:

```bash
aitbc bridge lock   --target-chain aitbc-test-island-1   --sender <user1-address>   --recipient 0xdef   --amount 9999999999999   --wallet-name user1
```

**Expected output:** HTTP 400 with `Amount ... exceeds bridge max lock amount ...` (when the max is set and the amount exceeds it). On a cap-less dev/test node the same command instead answers `Insufficient balance`/`Sender account not found` — the documented refusal is unreachable there.

### Step 7: Refund delay

After a successful lock, an immediate refund is rejected while the lock is
still unsealed — HTTP 400 `Lock ... not yet sealed (height unsealed) -
refund refused; retry after the lock seals` (the lock seals on the
submitting node's next proposal turn — up to ~3 minutes on the
4-validator test mesh; see the seal-timing note above).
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

Reads the bridge contract balance on a chain. `--chain-id` must be a chain
the node knows — on the sandbox mesh that is `aitbc-test-1` (`ait-mainnet`
is not a mesh chain):

```bash
aitbc bridge balance --chain-id aitbc-test-1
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

Builds the merkle proof for a **sealed** lock — `bridge proof` answers 404
`Lock transaction … not found` while the lock tx is still in the mempool,
so mint a lock first and wait for it to seal (on the submitting node's
next proposal turn — up to ~3 minutes on the 4-validator test mesh):

```bash
aitbc bridge lock \
  --target-chain aitbc-test-island-1 \
  --sender <user1-address> --recipient <user2-address> \
  --amount 100 --wallet-name user1
aitbc bridge pending   # the transfer leaves "pending" once the lock seals
aitbc bridge proof --transfer-id <transfer-id> --output /tmp/proof.json
```

`<transfer-id>` is the `transfer_id` printed by `bridge lock` (also visible
in `bridge pending`). The proof JSON carries `chain_id`, `block_height`,
`block_hash`, `state_root` — step 17 consumes it.

### Steps 13–17: validator key operations

Steps 13–17 sign with validator/admin keys. The deprecated `--private-key`
/ `--admin-private-key` flags expose key material in the process list —
use `--private-key-file` / `--admin-private-key-file` (or the
`$AITBC_BRIDGE_PRIVATE_KEY` / `$AITBC_BRIDGE_ADMIN_PRIVATE_KEY` env vars,
or the interactive prompt). On the sandbox the validator identity `val-hub`
is also in `BRIDGE_ADMIN_ADDRESSES`; stage its key once:

```bash
umask 077
python3 -c 'import json;print(json.load(open("/root/.aitbc/wallets/val-hub.json"))["private_key"],end="")' > /tmp/val-hub.key
```

All commands run against the hub RPC (`--rpc-url`/`--source-rpc`/
`--target-rpc` default to `http://localhost:8202/rpc` — pass it explicitly
when not on the hub).

#### Step 13: Attest a header

Signs a block header as a bridge validator and stores it. `--height`
defaults to the source chain's latest block:

```bash
aitbc bridge attest \
  --source-rpc http://127.0.0.1:8202/rpc --chain-id aitbc-test-1 \
  --private-key-file /tmp/val-hub.key \
  --admin-private-key-file /tmp/val-hub.key
```

#### Step 14: Ingest a source header

Fetches a header from the source RPC and stores it (add `--re-sign` with
`--private-key-file` to re-sign as the local validator instead):

```bash
aitbc bridge ingest-header \
  --source-rpc http://127.0.0.1:8202/rpc \
  --target-rpc http://127.0.0.1:8202/rpc \
  --chain-id aitbc-test-1 \
  --admin-private-key-file /tmp/val-hub.key
```

#### Step 15: Register a bridge validator

Registers a validator on the bridge contract. Use the node's provisioned
validator identity — registering a foreign key rotates the set. On the
sandbox `val-hub` is epoch 1's admin/validator:

```bash
aitbc bridge register-validator \
  --chain-id aitbc-test-1 \
  --address 0xba5249B3a5187299BBe318F8b276b98093885169 \
  --public-key 0x51974a5974216ee4b3480671bd14329d27c4845e020f638cb67e5322679f986cf057a437151a44e7df3fb2fbe66cd8b90c71dc231ef3bf9957e563ccb29857e0 \
  --private-key-file /tmp/val-hub.key \
  --admin-private-key-file /tmp/val-hub.key \
  --epoch 1
```

#### Step 16: Sign a stored proof

Adds validator signatures to the proof from step 12 (repeat
`--private-key-file` per signer for multi-sig; the first becomes
`proposer_signature`):

```bash
aitbc bridge sign-proof \
  --proof-file /tmp/proof.json \
  --private-key-file /tmp/val-hub.key \
  --output /tmp/signed-proof.json
```

#### Step 17: Store a signed header

Writes the signed proof's header to the target node. Runs after step 16 —
it consumes `/tmp/signed-proof.json`:

```bash
aitbc bridge store-header \
  --proof-file /tmp/signed-proof.json \
  --admin-private-key-file /tmp/val-hub.key
```

`sign-proof` preserves the sealed block's own consensus signature as
`block_signature` in the proof file, and `store-header` sends it verbatim
with the block's real header fields — the stored signature is the one the
block was actually sealed under, so it verifies. Nodes reject (HTTP 400) any
header update that would replace a *verified* stored signature with one
that does not verify (#4938): a proof-payload signature must never overwrite
the header signature, or every proof anchored at that height fails and
pending locks on the block strand until manual refund.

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

- [Bridge threat model](../architecture/bridge-threat-model.md)
- [Next Scenario: Mempool Eviction Order](./23_mempool_eviction_order.md)

---

*Last updated: 2026-12-20 (v1.5: step 3 expected output pinned to the verbatim 422 the node answers; schema validation precedes the replay-guard check, #4944)*
*Version: 1.5*
