# Mempool Abort-Requeue Dead-Letter Recovery

**Level**: Advanced (operator/player lane — sandbox ops)
**Status**: sealed — replayed on `aitbc-lt`, build `9e9e4f4981`, 2026-12-22 (seeded induction, steps 1–7)
**Prerequisites**: Scenario 23 (mempool admission) or equivalent; `AGENTS/sandbox.md`; drill or `test` mesh with DatabaseMempool (`MEMPOOL_DB_URL` → sqlite `chain.db` on sandbox meshes)
**Estimated Time**: 30 minutes (accelerated sandbox path); +20 minutes if waiting for natural exhaustion
**Last Updated**: 2026-12-22
**Version**: 1.1

**Legs**: 7 (6 CLI + 1 optional validation)

**Audit**: GitHub audit **F-04** (mempool abort-requeue dead-letter operator recovery). Product code: **#4884**.

## Navigation Path

[Documentation Home](../README.md) > [Agent Scenarios](./README.md) > *You are here*

breadcrumb: Home > Scenarios > Mempool Abort-Requeue Dead-Letter Recovery

---

## Scenario Overview

Proposal abort (#4607) requeues drained-but-unsealed mempool transactions.
When ``add()`` keeps failing, #4659 parks the payload in
``mempool_requeue_outbox`` and retries through full admission on each
proposal selection. After ``mempool_requeue_outbox_max_attempts`` (default
25) or ``mempool_requeue_outbox_ttl_seconds`` (default 3600), exhausted rows
**archive** to ``mempool_requeue_dead_letter`` instead of being dropped
(#4884). This play proves the archive contract and the operator inspect +
confirmed requeue path.

**Never run induction or SQL acceleration on the live fleet** — sandbox meshes
only.

### Use Case

Operators need evidence that a transaction parked by abort-requeue cannot
vanish at the retry cap: the payload, ``attempts``, and ``terminal_reason``
remain inspectable, and recovery is deliberate (``--confirm`` at every layer)
with admission only through the normal ``retry_requeue_outbox`` → ``add``
path.

### What You'll Learn

- How to read ``mempool_requeue_outbox_pending`` and dead-letter archive
  journal lines on a proposer
- CLI inspection: ``aitbc node mempool dead-letter``
- CLI recovery: ``aitbc node mempool requeue <tx_hash> --confirm``
- SQLite read-back of ``mempool_requeue_dead_letter`` when validating fields
- What **not** to expect (no auto-admit, no requeue without ``--confirm``)

---

## Prerequisites

### Knowledge Required

- `AGENTS/drill-evidence-template.md` — evidence block for ledger comments
- Scenario [97](./97_bridge_ledger_outage.md) — parallel dead-letter /
  ``--confirm`` pattern on the bridge ledger (different store)

### Tools Required

- AITBC CLI (`aitbc`) on `$PATH` with ``aitbc node mempool --help`` listing
  ``dead-letter`` and ``requeue`` (#4884)
- redacted-host Incus access and `~/repos/aitbc-sandbox/test/sandbox-power.sh`
- `sqlite3` inside the proposer container (read-only inspection; optional
  sandbox acceleration)

### Setup Required

- One sandbox mesh up (`drill` or `test` — at most two meshes per power
  rule). Pick the **proposer** container as `<proposer>` (hub on that mesh).
- Blockchain node uses **DatabaseMempool** — on sandbox meshes
  ``MEMPOOL_DB_URL`` points at the chain sqlite file (e.g.
  `/var/lib/aitbc/data/<chain_id>/chain.db`).
- CLI auth to RPC: export the proposer's ``BLOCKCHAIN_RPC_API_KEY`` (same
  pattern as scenario 97 bridge ledger commands).
- Record chain id as `<chain_id>` (e.g. `bc-2` on drill meshes).

---

## Operator CLI surface (exists today)

| Action | Command |
|--------|---------|
| Seed an outbox row (sandbox only) | ``aitbc node mempool seed <tx_hash> --content '<tx json>' --confirm --node-url http://<proposer>:8202`` (#4962; 403 unless the node sets ``MEMPOOL_REQUEUE_SEED_ENABLED=true``) |
| List DLQ rows (read-only) | ``aitbc node mempool dead-letter --node-url http://<proposer>:8202 [--chain-id <chain_id>]`` |
| Requeue one row | ``aitbc node mempool requeue <tx_hash> --confirm --node-url http://<proposer>:8202`` |
| Refuse without confirm | ``aitbc node mempool requeue <tx_hash>`` → CLI error (deliberate) |

RPC routes (for curl validation only): ``GET /rpc/mempool/requeue/dead-letter``,
``POST /rpc/mempool/requeue/dead-letter/requeue`` with body
``{"tx_hash":"…","confirm":true}``. Prefer CLI.

``--node-url`` takes the node base URL: the CLI adds ``/rpc`` itself, and a URL
ending in ``/rpc`` answers 404.

---

## Step-by-Step Workflow

### Step 1: Baseline

On `<proposer>` (or via CLI with ``--node-url``):

```bash
aitbc prometheus metric --name mempool_requeue_outbox_pending_<chain_id> --url http://127.0.0.1:9009/metrics
aitbc prometheus metric --name mempool_requeue_dead_letter_total_<chain_id> --url http://127.0.0.1:9009/metrics
aitbc node mempool dead-letter --node-url http://127.0.0.1:8202 --chain-id <chain_id>
```

**Expected**: pending gauge 0 (or no series); dead-letter list empty;
``mempool_requeue_dead_letter`` table empty in sqlite:

```bash
sudo incus exec <proposer-container> -- sqlite3 /var/lib/aitbc/data/<chain_id>/chain.db \
  "SELECT COUNT(*) FROM mempool_requeue_dead_letter;"
```

### Step 2: Park at least one outbox row (sandbox)

Goal: a row in ``mempool_requeue_outbox`` before exhaustion.

**Seeded path (deterministic, used for the sealed run):**

On the proposer only, add ``MEMPOOL_REQUEUE_SEED_ENABLED=true`` and a high
``MIN_FEE`` (e.g. ``1000000``) to the node's env, restart that one node, then
park a transaction whose fee is below the floor:

```bash
aitbc node mempool seed <tx_hash> --confirm --node-url http://127.0.0.1:8202 --chain-id <chain_id> \
  --content '{"type":"TRANSFER","from":"0x000000000000000000000000000000000000dEaD","to":"0x000000000000000000000000000000000000bEEF","amount":1,"fee":36,"nonce":0,"payload":{}}'
```

``<tx_hash>`` may be any unused 32-byte hex label when ``--content`` is given.
Each retry then fails with ``Fee 36 below minimum 1000000``. Never set the seed
flag on the live fleet.

**Sandbox path (natural, slow):**

1. Submit a small transfer from a funded wallet on the mesh:
   ``aitbc transactions send …`` (record ``<tx_hash>``).
2. On `<proposer>` only, raise admission bar so requeue ``add()`` refuses —
   sandbox-only env edit, e.g. set a high ``min_fee`` in
   `/etc/aitbc/aitbc-blockchain-node.env` (or the node's effective settings
   source), then ``systemctl restart aitbc-blockchain-node`` **one validator
   only** (never two validators at once).
3. Provoke drained-but-unsealed work: a proposal round that drains the
   mempool then aborts without sealing (journal shows
   ``[PROPOSE] failed to requeue unsealed tx``) **or** wait for outbox
   retries on the parked payload.

Confirm a parked row:

```bash
journalctl -u aitbc-blockchain-node -n 300 --no-pager | rg -i 'requeue outbox|failed to requeue'
aitbc prometheus metric --name mempool_requeue_outbox_pending_<chain_id> --url http://127.0.0.1:9009/metrics
sudo incus exec <proposer-container> -- sqlite3 /var/lib/aitbc/data/<chain_id>/chain.db \
  "SELECT tx_hash, attempts, last_error FROM mempool_requeue_outbox WHERE chain_id='<chain_id>';"
```

**Expected**: at least one outbox row; pending gauge ≥ 1.

> Natural induction depends on consensus behaviour; prefer the seeded path.

### Step 3 (optional): Sandbox acceleration to dead-letter

Skip if step 2 already archived a row (``terminal_reason`` in journal:
``archived requeue outbox row``).

With the node **running**, on `<proposer>` only, bump attempts near the cap
(default max 25 — use 24 so the next selection archives):

```bash
sudo incus exec <proposer-container> -- sqlite3 /var/lib/aitbc/data/<chain_id>/chain.db \
  "UPDATE mempool_requeue_outbox SET attempts=24 WHERE chain_id='<chain_id>' AND tx_hash='<tx_hash>';"
```

Wait for the next proposal selection (watch logs / chain height). Restore
any sandbox-only ``min_fee`` override and restart the node when done.

**Expected**: outbox row gone; archive journal line with
``reason=max_attempts`` (or ``ttl_exceeded`` if TTL shortcut used per
#4659 tests).

### Step 4: Verify dead-letter fields (CLI + SQL)

```bash
aitbc node mempool dead-letter --node-url http://127.0.0.1:8202 --chain-id <chain_id>
sudo incus exec <proposer-container> -- sqlite3 -header -column \
  /var/lib/aitbc/data/<chain_id>/chain.db \
  "SELECT chain_id, tx_hash, attempts, terminal_reason, archived_at FROM mempool_requeue_dead_letter WHERE chain_id='<chain_id>';"
```

**Expected** for `<tx_hash>`:

| Field | Expect |
|-------|--------|
| ``chain_id`` | `<chain_id>` |
| ``tx_hash`` | matches parked tx |
| ``attempts`` | ≥ cap (25 default) when ``terminal_reason=max_attempts`` |
| ``terminal_reason`` | ``max_attempts`` or ``ttl_exceeded`` |
| ``content`` | full tx payload (JSON in CLI / sqlite ``content`` column) |
| ``archived_at`` | positive unix timestamp |

Mempool must **not** contain the tx hash yet (DLQ is inert until requeue).

```bash
aitbc transactions pending --rpc-url http://127.0.0.1:8202
```

### Step 5: Refuse unconfirmed requeue

```bash
aitbc node mempool requeue <tx_hash> --node-url http://127.0.0.1:8202
```

**Expected**: CLI refusal — ``--confirm`` required.

### Step 6: Deliberate operator requeue

The retry runs only when this node proposes, so on a four-validator mesh allow
several block intervals. With the dummy sender above the tx is readmitted and
then skipped at proposal: ``transactions status`` reports ``rejected``
(``sender account not found``), which shows it passed ``add()``.

Fix admission if step 2 raised ``min_fee`` so the tx can pass ``add()`` once
requeued. Then:

```bash
aitbc node mempool requeue <tx_hash> --confirm --node-url http://127.0.0.1:8202 --chain-id <chain_id>
aitbc node mempool dead-letter --node-url http://127.0.0.1:8202 --chain-id <chain_id>
sudo incus exec <proposer-container> -- sqlite3 /var/lib/aitbc/data/<chain_id>/chain.db \
  "SELECT tx_hash, attempts FROM mempool_requeue_outbox WHERE chain_id='<chain_id>' AND tx_hash='<tx_hash>';"
```

**Expected**: CLI success; DLQ empty for that hash; outbox row present with
``attempts`` reset (fresh budget). The tx enters the live mempool only after
the next ``retry_requeue_outbox`` → ``add()`` on proposal selection — not
immediately inside the requeue RPC.

Poll until admitted or sealed:

```bash
aitbc transactions pending --rpc-url http://127.0.0.1:8202
aitbc transactions status --tx-hash <tx_hash> --rpc-url http://127.0.0.1:8202
```

### Step 7: Metrics and cleanup

Requeue series carry a ``_<chain_id>`` suffix and belong to the node process
(``:9009/metrics`` inside the container), not to the RPC ``/metrics`` on 8202,
which showed none in the sealed run. Counters reset on restart, so read them
before reverting env changes.

```bash
aitbc prometheus metric --name mempool_requeue_outbox_pending_<chain_id> --url http://127.0.0.1:9009/metrics
aitbc prometheus metric --name mempool_requeue_dead_letter_requeued_total_<chain_id> --url http://127.0.0.1:9009/metrics
```

Revert sandbox env overrides (``MIN_FEE``, the seed flag), restart, and confirm
the seed command answers 403 and the outbox table is empty.

---

## Validation (unit — no mesh required)

Pins the #4884 contract without Incus:

```bash
cd /opt/aitbc
export TMPDIR=$HOME/windsurf/aitbc/tmp
/opt/aitbc/venv/bin/pytest apps/blockchain-node/tests/test_mempool_requeue_deadletter_4884.py -q
```

---

## Evidence

Use `AGENTS/drill-evidence-template.md`. Minimum decisive outputs:

- ``aitbc node mempool dead-letter`` JSON/table with ``terminal_reason``
- sqlite ``mempool_requeue_dead_letter`` row for ``<tx_hash>``
- ``aitbc node mempool requeue … --confirm`` success line
- ``transactions status`` or pending list showing post-requeue admission path

Record mesh label exactly (`env/aitbc-drill`, etc.) and proposer build SHA.

---

## Verification

- Step 4: DLQ row fields match table; mempool empty while archived.
- Step 5: requeue without ``--confirm`` refused.
- Step 6: confirmed requeue clears DLQ, repopulates outbox, then admits via
  normal selection only.
- Optional pytest leg passes on the cited build.

---

## See Also

- [#4884](https://gitea.bubuit.net/oib/AITBC/issues/4884) — dead-letter
  archive + operator requeue surface
- [Scenario 23](./23_mempool_eviction_order.md) — mempool admission /
  eviction
- [Scenario 97](./97_bridge_ledger_outage.md) — bridge ledger dead-letter
  (separate outbox)
- CLI: `docs/cli/commands/node-mempool-dead-letter.md`,
  `docs/cli/commands/node-mempool-requeue.md`
