# Fresh-Genesis Bootstrap Audit (drill-mesh-2)

**Level**: Advanced (operator/player lane — sandbox ops)
**Status**: runnable — drill2 is a clean fresh-genesis substrate since the #4288 envelope-loss heal (6 Dec 2026, converged @13706+)
**Prerequisites**: redacted-host Incus `raid1` project access; `~/repos/aitbc-sandbox/test/sandbox-power.sh`; scenarios 91–93 understood
**Estimated Time**: 60–90 minutes
**Last Updated**: 2026-12-20
**Version**: 1.1

**Legs**: 8

## Navigation Path

[Documentation Home](../README.md) > [Agent Scenarios](./README.md) > *You are here*

breadcrumb: Home > Scenarios > Fresh-Genesis Bootstrap Audit

---

## Scenario Overview

`drill-mesh-2` (`aitbc-drill2-*`, chain `aitbc-drill-1`) is the sandbox's
only **fresh-genesis** mesh: its own validator keys, its own history
starting at block 0, and — uniquely — a chain young enough that
genesis-time behavior is still observable. The `test` mesh is ~22k
blocks deep; every "wait N blocks" leg there measures maturity against
accumulated state. On drill2 the same legs measure against **t=0**.

This scenario audits the genesis substrate itself: is the chain
provably fresh, do genesis allocations match the declared validator
set, do early-height edge cases behave, and can the first economic
lifecycle (wallet → fund → transfer → stake) run end-to-end on a
chain with zero prior history?

It also produces the **early-height perf baseline**: block-processing
and sync-import latencies on a chain with no history, which is the
cleanest possible comparison against the test mesh's accumulated-state
numbers.

### Use Case

Operators need confidence that a from-scratch deployment produces a
*correct* chain — not just a running one. This is the audit you run
after provisioning a new mesh (or, optionally, after a full drill2
rebuild) before trusting it as a scenario substrate.

### What You'll Learn

- How to prove a chain is genuinely fresh (genesis provenance)
- Whether genesis allocations match `VALIDATOR_SET` and env fixtures
- Early-height edge cases: block 0/1 shape, first proposer, first tx
- The first-wallet lifecycle on a chain with an empty registry
- Time-locked mechanics measured from genesis (unstake maturity etc.)
- Fresh-chain perf baselines vs. accumulated-state baselines

---

## Prerequisites

### Knowledge Required

- `AGENTS/sandbox.md` — mesh table; drill2 = fresh genesis `aitbc-drill-1`
- Scenarios 91–93 — mesh switching, alert map, parity classes
- Issue #4288/#4289 — envelope-loss bug context (this chain was healed;
  its early blocks now carry backfilled envelopes)

### Tools Required

- redacted-host shell; `curl`, `python3 -m json.tool`, `sqlite3` (read-only probes)
- `~/repos/aitbc-sandbox/test/sandbox-power.sh`
- `~/repos/aitbc-sandbox/test/mesh-lifecycle-playbook.md` — canonical mesh power-up/lock/alert-baseline semantics (#4835)
- `~/repos/aitbc-sandbox/test/drill2/provision.sh` — the provisioning
  recipe this audit verifies

### Setup Required

- `sandbox-power.sh status`, then `only` — it stops every mesh it does
  NOT name. Under the parallel-mesh rule (at most two meshes run) keep
  `test` alive with `only test drill2`; use bare `only drill2` only
  when test should stop too (e.g. a quiet host for the step-7 timing
  leg and no open timers on test). Takes the sandbox lock (#4828):
  `sandbox-lock: REFUSED` = another session holds the mesh — wait or
  coordinate; override deliberately via `AITBC_SANDBOX_LOCK_OVERRIDE=1`
  or `~/repos/aitbc-sandbox/test/sandbox-lock.sh break` (recorded). See
  `~/repos/aitbc-sandbox/test/mesh-lifecycle-playbook.md` §2.
- ~10 min settle time after boot before timing-sensitive legs

---

## Parity Rules

- **Freshness claims need proof**: "it's a fresh chain" is verified by
  evidence (genesis block fields, height-vs-provisioning-date), not by
  the mesh's reputation.
- **Empty is correct**: an empty wallet registry, empty market history,
  and zero reputation are *expected* on fresh genesis — same rule as S93.
- **A genesis break** = allocation mismatch, validator-set drift,
  early-block malformed data, or a lifecycle step that only works
  because of hidden fixtures. Every break mints a Gitea finding.
- Everything here is **read-only except the explicit economic leg**
  (step 6), which creates wallets and sends sandbox-local AIT — record
  spend in the run log, not the fleet spend table.

---

## Step-by-Step Workflow

### Step 1: Genesis provenance

Prove the chain is genuinely fresh and self-consistent:

```bash
HUB=aitbc-drill2-hub
sudo -n incus exec $HUB -- curl -s http://127.0.0.1:8202/rpc/network-info | python3 -m json.tool
sudo -n incus exec $HUB -- curl -s http://127.0.0.1:8202/rpc/head | python3 -c 'import json,sys;print(json.load(sys.stdin))'
sudo -n incus exec $HUB -- curl -s http://127.0.0.1:8202/rpc/block/0 | python3 -m json.tool | head -40
sudo -n incus exec $HUB -- curl -s http://127.0.0.1:8202/rpc/block/1 | python3 -m json.tool | head -40
```

Record: chain id (`aitbc-drill-1`), block-0 timestamp (should match the
drill2 provisioning date ~early Dec), block-1 proposer, and confirm the
height is far below test mesh's (~22k) — i.e., independent history, not
a truncated clone.

### Step 2: Genesis allocation vs. declared validators

```bash
sudo -n incus exec $HUB -- grep -E '^VALIDATOR_SET' /etc/aitbc/blockchain.env | head -5
sudo -n incus exec $HUB -- bash -c 'ls /etc/aitbc/ | grep -iE "valid|secret"; test -f /etc/aitbc/validator-secrets.env && echo "validator secrets file present (never print its contents)"'
```

Cross-check: every address in `VALIDATOR_SET` should trace to a genesis
allocation or a funded wallet. Do **not** grep `VALIDATOR_KEYS` — on a
mesh that keeps key material in `blockchain.env` the match prints private
keys; validator secrets live in `/etc/aitbc/validator-secrets.env` and
are checked by name only. Since #4642 `provision.sh` also seeds funded
file wallets on the hub (`/root/.aitbc/wallets/`: `treasury`,
`authority`, `user1`, `user2`, `val-hub`/`val-n1`/`val-n2`/`val-n3`), so
"no wallet files" is no longer the fresh-mesh expectation — verify the
seeded set is present instead. Check genesis balances via the explorer
or chain RPC for each validator address.

**Expected**: 4 validators, all funded enough to pay tx fees; any
validator with zero balance and no genesis allocation is a finding
(chain can't produce fee-paying blocks from it).

### Step 3: Early-height edge cases

Probe the boundary blocks a fresh chain exercises:

```bash
for h in 0 1 2 100; do
  sudo -n incus exec $HUB -- curl -s "http://127.0.0.1:8202/rpc/block/$h" \
    | python3 -c 'import json,sys; b=json.load(sys.stdin); print(b.get("height"), b.get("hash","")[:18], len(b.get("transactions",[])))'
done
```

**Expected**: heights return monotonically, block 0 is the genesis
shape (no parent / parent=0), early blocks carry only provisioning-time
txs. Record tx counts — genesis should be near-empty.

Also confirm first *economic* tx: query the explorer's earliest
transactions and identify what the provisioning itself put on-chain
(validator registrations? allocations?). If block 1+ is completely
empty and production only started later, note the gap.

### Step 4: Fresh-chain alert baseline

```bash
sudo -n incus exec $HUB -- curl -s http://127.0.0.1:8100/api/alerts | python3 -m json.tool | head -60
```

> **Dead-rule reseed (#4826):** the hub's dead-rule ignore-env
> regenerates on every power-up — `aitbc_dead_rule_metric` deltas in
> the seeded-ignore class are expected across cycles, not findings. See
> `~/repos/aitbc-sandbox/test/mesh-lifecycle-playbook.md` §4.

**Expected**: `prometheus_ok:true`; pending alerts limited to known
fresh-boot classes (`EscrowResidueCheckStale` until first hourly tick,
`SyncImportPhaseSlow`/`BlockProcessingTooSlow` during catch-up). Any
firing alert on a *settled* fresh chain (post ~30 min uptime) is a
finding — this is the cleanest possible alert baseline because there is
no accumulated-state excuse.

### Step 5: Time-locked mechanics from t=0

Fresh genesis makes maturity math observable. Pick one lock-up leg
(e.g. unstake maturity, governance proposal delay, vesting if present)
and verify the *clock starts at genesis*, not at first interaction:

- Read the relevant env/config for the lock duration (blocks or
  seconds)
- Compute expected unlock height = activation height + duration
- Confirm current head vs. that bound; if the leg was activated early,
  you may be able to observe or approach maturity within the session

Record the measured duration vs. documented value — a mismatch on a
fresh chain is a clean finding (no history to confound it).

### Step 6: First economic lifecycle (the only mutating leg)

Since #4642 `provision.sh` seeds funded file wallets on the hub — the
"empty registry" expectation no longer holds. List what provisioning
materialized, then create the first *new* wallet and run the lifecycle:

```bash
sudo -n incus exec $HUB -- aitbc wallet list
sudo -n incus exec $HUB -- aitbc wallet create --name s94-econ --no-encrypt
sudo -n incus exec $HUB -- aitbc wallet list
```

`aitbc` is the provisioning wrapper on `PATH` inside the container
(`/usr/local/bin/aitbc`); `./aitbc` inside `/opt/aitbc` is the repo
directory, not the command. Pick any unused name — `wallet create`
aborts if the name exists (a prior run's `first-wallet` may already be
there). `--name` is required and `--no-encrypt` keeps the leg
non-interactive —
the seeded fixtures are plaintext wallets that need no password. For an
encrypted wallet pass a password source instead (`--password-file`,
`--password-stdin`, or `AITBC_WALLET_PASSWORD_<NAME>`); there is no TTY
prompt inside `incus exec`.

Then: check its balance (zero — a fresh wallet), fund it from a
provisioned funded wallet (`treasury` is the 360e9 genesis whale and
bridge payout identity — prefer `user1`/`user2`/`authority` for ad-hoc
sandbox sends), send a minimum dust transfer, and verify it seals +
appears in the explorer within a few blocks.

**If no fundable wallet exists**: that itself is the finding — a fresh
mesh with no documented funding path can't run economic legs. Record
it and mint `kind/gap`; the remediation is a provisioning step
(create+fund a `faucet` wallet at genesis), which belongs in
`drill2/provision.sh`.

### Step 7: Early-height perf baseline

While the chain is quiet, sample the perf metrics S92/S93 surfaced:

```bash
sudo -n incus exec $HUB -- curl -s http://127.0.0.1:9090/api/v1/query \
  'histogram_quantile(0.95, sum by (le) (rate(blockchain_block_processing_duration_seconds_bucket[5m])))' \
  | python3 -m json.tool
sudo -n incus exec $HUB -- curl -s http://127.0.0.1:9090/api/v1/query \
  'histogram_quantile(0.99, sum by (le) (rate(blockchain_sync_import_phase_seconds_bucket[5m])))' \
  | python3 -m json.tool
```

(adjust metric names to whatever `aitbc_rules.yml` actually scrapes —
check `/opt/aitbc-ops/scripts/monitoring/aitbc_rules.yml` for the real
series). Record p95/p99 on the fresh chain; compare against test-mesh
values from the S93 play (~post-restart elevated). A fresh chain should
be *faster* (smaller state, shorter db) — if it's slower, that's a
finding, not noise.

### Step 8: Findings, optional rebuild note, restore

- Every break → Gitea issue (`kind/bug` or `kind/gap`, `mark/sandbox`,
  `mark/scenario`), citing S94 and the evidence file.
- **Optional destructive leg** (sandbox operator role — the 14 Dec
  2026 operator word grants the player lane operator permissions inside
  sandbox meshes; production targets stay gated): full
  drill2 rebuild via `drill2/provision.sh` to verify provisioning
  repeatability end-to-end. This wipes chain.db — it is the nuclear
  option and doubles as the ultimate freshness proof (height returns to
  ~0). Skip unless a rebuild is actually wanted.
- `sandbox-power.sh only test` (sandbox lock applies — REFUSED =
  another holder; see `~/repos/aitbc-sandbox/test/mesh-lifecycle-playbook.md` §2);
  confirm test RUNNING, head advancing, 0 failed units.

---

## Expected Outcomes

- Genesis provenance proven with block-0/1 evidence, not assertion
- Validator-set ↔ genesis-allocation consistency verified
- Early-height edge cases recorded (block 0/1/2/100 shape)
- First-wallet lifecycle result: PASS, or a minted `kind/gap` for the
  missing funding path
- Fresh-chain perf baseline numbers for comparison with test mesh
- Optional: drill2 rebuild verification (if approved)
- Canonical `test` state restored

## Validation

```bash
~/repos/aitbc-sandbox/test/sandbox-power.sh status     # only test RUNNING
sudo -n incus exec aitbc-test-hub -- \
  curl -s http://127.0.0.1:8202/rpc/head                # advancing
sudo -n incus exec aitbc-test-hub -- bash -c \
  'systemctl list-units "aitbc-*" --state=failed --no-legend | wc -l'  # 0
```

Evidence convention: `~/windsurf/aitbc/scenarios/evidence/94/` —
`step1-genesis.txt`, `step2-allocations.txt`, `step3-early-blocks.txt`,
`step4-alerts.txt`, `step5-timelock.txt`, `step6-lifecycle.txt`,
`step7-perf.txt`, `PARITY.md`-style summary if breaks found.

---

## Related Resources

- `AGENTS/sandbox.md` — mesh table; drill2 provisioning notes
- `~/repos/aitbc-sandbox/test/drill2/provision.sh` — the recipe under audit
- `~/repos/aitbc-sandbox/test/wallet-registry-seed.sh` — parameterized
  6 Dec (`<container> <chain-id>` args); drill2's hub already carries the
  provisioned wallet fixtures (#4642), so seeding targets other meshes
- Scenarios 91–93 — mesh resilience, fault injection, parity
- Issue #4288 — envelope-loss fork (healed; this chain's early blocks
  carry backfilled envelopes — itself evidence the bug reached history)
- Issue #4289 — `ENVELOPE-LOSS-UNSERVABLE-TX-1` (open product bug)

---

*Last updated: 2026-12-20 (v1.1: steps 2/6/7 drift — VALIDATOR_KEYS grep could print key material, provisioned wallets documented (#4642), wallet create syntax + password sources, real prometheus series names (#4943); setup power step rewritten for the parallel-mesh rule — `only` names keep-alive meshes, `only test drill2` usual case (#4942))*
*Version: 1.1*
