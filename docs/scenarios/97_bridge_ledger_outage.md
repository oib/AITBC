# Shared Bridge Ledger Outage and Recovery

## Navigation Path

**Home** > **Scenarios** > **Shared Bridge Ledger Outage and Recovery**

## Scenario Overview

### Use Case

Several nodes accept bridge locks and register them in one shared transfer
ledger (`BRIDGE_LEDGER_URL`). The ledger host goes down while another node
takes a lock. This drill proves the transfer is neither lost nor processed
twice: the source node parks the write in its outbox, replays it when the
ledger returns, and the relayer releases it once.

### What You'll Learn

- How to tell which node hosts the shared ledger and which nodes write to it
- What the outbox metrics show during and after an outage
- How to check that a delayed transfer was released exactly once

## Prerequisites

- A sandbox mesh with `BRIDGE_LEDGER_URL` set on the rpc nodes (never the
  live fleet). Below, `<ledger-host>` is the node that URL points at and
  `<source>` is a different node.
- A funded wallet, on a host whose CLI can reach `<source>`.
- An island chain served on `<ledger-host>` with its release relayer on.
- Permission to stop and start `aitbc-blockchain-rpc` on `<ledger-host>`.

Lock amounts are raw units (1 AIT = 36,000,000 units). 5,000 units is enough.

## Step 1: Baseline

On `<source>`, record the outbox counters. The rpc serves them on port 8202,
not on the default node metrics port:

```bash
aitbc prometheus metric --name bridge_ledger_outbox_pending --url http://127.0.0.1:8202/metrics
aitbc prometheus metric --name bridge_ledger_outbox_dead_pending --url http://127.0.0.1:8202/metrics
aitbc prometheus metric --name bridge_ledger_outbox_delivered_total --url http://127.0.0.1:8202/metrics
```

Record the recipient's island balance:

```bash
aitbc account get --address <recipient> --chain-id <island-chain> \
  --rpc-url http://<ledger-host>:<island-rpc-port>
```

## Step 2: Disconnect the ledger

On `<ledger-host>`, stop only the rpc unit:

```bash
systemctl stop aitbc-blockchain-rpc
```

The same unit carries that validator's attestation transport, so the mesh
runs one validator short until step 5. Do not take a second validator down,
and keep the window short.

## Step 3: Lock on the source node

```bash
aitbc bridge lock --rpc-url http://<source>:8202/rpc --target-chain <island-chain> \
  --sender <sender> --recipient <recipient> --amount 5000 --wallet-name <wallet>
```

**Expected**: the lock is accepted and returns a transfer id. A ledger
outage must not fail the lock.

## Step 4: Local persist

On `<source>`:

```bash
aitbc bridge status --transfer-id <transfer-id> --rpc-url http://<source>:8202/rpc
aitbc prometheus metric --name bridge_ledger_outbox_pending --url http://127.0.0.1:8202/metrics
aitbc prometheus metric --name bridge_ledger_outbox_dead_pending --url http://127.0.0.1:8202/metrics
```

**Expected**: the transfer exists locally; `outbox_pending` is at least 1 and
`dead_pending` stays 0. Restart `aitbc-blockchain-rpc` on `<source>` and read
`outbox_pending` again: the parked write survives a restart.

## Step 5: Recover

```bash
systemctl start aitbc-blockchain-rpc
```

## Step 6: Replay and release

Retries back off from 2 s up to 300 s and run at the start of each bridge
finalizer pass, so allow several minutes. Poll until the outbox is empty and
the transfer is terminal:

```bash
aitbc prometheus metric --name bridge_ledger_outbox_pending --url http://127.0.0.1:8202/metrics
aitbc bridge status --transfer-id <transfer-id> --rpc-url http://<ledger-host>:8202/rpc
```

## Step 7: No loss, no duplicate

- The recipient's island balance rose by exactly the locked amount, once
  (step 1 command).
- `bridge status` on `<ledger-host>` shows `completed`. `<source>` may keep
  showing `pending` until a refund is attempted (step 8) — known, #4954.
- `dead_pending` is 0 and every validator is at the same height.

## Step 8: The released transfer cannot be refunded

Sandbox only. Ask `<source>` to refund as the sender, first while the ledger is
still down (step 3, once the lock is sealed) and again after the release:

```bash
aitbc bridge unlock --transfer-id <transfer-id> --sender <sender> \
  --wallet-name <wallet> --rpc-url http://<source>:8202/rpc
```

**Expected**: both refused and the sender balance unchanged. During the
outage the refusal says the shared ledger could not be reached (fail closed);
after the release it says the transfer was already released. If a refund
succeeds the transfer was paid twice — that was the first play on 20 Dec 2026
(#4949, fixed).

## Step 9: A permanently rejected write (dead letter)

Sandbox only. On `<source>` add a wrong `BRIDGE_LEDGER_API_KEY=<anything>` line
to `/etc/aitbc/aitbc-blockchain-rpc.env` and restart `aitbc-blockchain-rpc`.
Take a lock as in step 3 (the ledger stays up), then read the dead letters
on `<source>` (the CLI needs the node's `BLOCKCHAIN_RPC_API_KEY` in its
environment):

```bash
aitbc bridge ledger dead-letters --rpc-url http://<source>:8202/rpc
aitbc prometheus metric --name bridge_ledger_outbox_dead_pending --url http://127.0.0.1:8202/metrics
```

**Expected**: one `register_transfer` row with `terminal_reason`
`rejected:http 403`, `dead_pending` 1, and after the alert's hold time the
`BridgeLedgerDeadLetterPending` alert on the mesh alerts API. The transfer
is not on the ledger and is not released. Remove the wrong key line and
restart the rpc before the next step.

## Step 10: Deliberate recovery

Requeue without the flag is refused; with it the write is delivered and the
transfer releases once:

```bash
aitbc bridge ledger requeue --dead-id <dead-id> --rpc-url http://<source>:8202/rpc
aitbc bridge ledger requeue --dead-id <dead-id> --confirm --rpc-url http://<source>:8202/rpc
```

For a transfer you do not want delivered, refund the lock (step 8 command, no
release exists) and write the dead letter off. Do **not** requeue a refunded
lock:

```bash
aitbc bridge ledger resolve --dead-id <dead-id> --reason "lock refunded" --confirm \
  --rpc-url http://<source>:8202/rpc
```

## Step 11: Reconcile

```bash
aitbc bridge ledger reconcile --rpc-url http://<source>:8202/rpc
aitbc bridge ledger dead-letters --rpc-url http://<source>:8202/rpc
```

**Expected**: local rows that disagree with the ledger are listed
(`status_repaired`, `ledger_ahead`); a refunded row is pushed to the ledger as
refunded, so it can never be released. `dead_pending` returns to 0.

## Verification

- Steps 3 to 7 pass with one transfer id and one release; step 8 is refused both
  times; step 9 shows the dead letter and the alert; steps 10 and 11 clear it
  with one release for the requeued transfer and none for the refunded one.

## See Also

- `docs/scenarios/88_bridge_island_lock_release.md` — the healthy lock and
  release path
