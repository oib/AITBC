# Mesh Resilience & Alert Contract

**Level**: Advanced (operator/player lane — sandbox ops)
**Status**: runnable — meshes carry the full service plane + per-mesh Prometheus since 6 Dec 2026
**Prerequisites**: redacted-host Incus `raid1` project access; `~/repos/aitbc-sandbox/test/sandbox-power.sh`; all four meshes code-synced (`9f9881a02c`+)
**Estimated Time**: 45 minutes
**Last Updated**: 2026-12-06
**Version**: 1.0

**Legs**: 8

## Navigation Path

[Documentation Home](../README.md) > [Agent Scenarios](./README.md) > *You are here*

breadcrumb: Home > Scenarios > Mesh Resilience & Alert Contract

---

## Scenario Overview

The A2 sandbox grew a second axis on 6 Dec 2026: **mesh diversity**
(`test` clone-history / `drill` test-clone / `drill2` fresh-genesis /
`fuzz` single-node), a **full dynamic service plane on every mesh hub**
(gateway, coordinator-api, explorer, market, exchange, governance,
wallet, trading, agent-coordinator), **per-mesh Prometheus + alert
watcher**, and the **parallel-mesh power rule** (up to two sandbox
meshes may run concurrently — `sandbox-power.sh only <mesh> [<mesh>]`,
which stops every mesh it does not name).

This scenario plays that infrastructure itself: mesh switching, service
parity, the alert lifecycle under injected faults, and forked-follower
detection/recovery. It is the first scenario whose subject is the sandbox
control plane rather than chain state.

### Use Case

Operators and players need confidence that (a) mesh switching is safe and
reversible, (b) the observability contract fires and resolves honestly on
every mesh — not just test — and (c) a diverged follower is detected,
diagnosed, and recovered. The drill2-r1 fork (open since 15 Nov, invisible
until monitoring landed) is the canonical fixture.

### What You'll Learn

- The `sandbox-power.sh only <mesh> [<mesh>]` contract and its persistence guarantees
- Per-mesh service-plane and alert-endpoint parity checks
- The alert lifecycle: inject fault → `alertname` fires → resolve → clears
- Divergence signatures (`V9ShadowRejection`, `SyncLagHigh`, state-root
  mismatch journal lines) and the resync recovery path

---

## Prerequisites

### Knowledge Required

- `AGENTS/sandbox.md` topology + the parallel-mesh (two-mesh) power rule
- `AGENTS/alerts.md` sweep procedure
- Incus container basics (`sudo -n incus --project raid1`)

### Tools Required

- redacted-host shell (this scenario runs on the IDE host, not inside a node)
- `curl`, `jq`/`python3 -m json.tool`
- `~/repos/aitbc-sandbox/test/sandbox-power.sh`
- `~/repos/aitbc-sandbox/test/mesh-lifecycle-playbook.md` — canonical mesh power-up/lock/alert-baseline semantics (#4835)

### Setup Required

- Meshes provisioned per `AGENTS/sandbox.md` (service plane +
  monitoring installed 6 Dec)
- Web forwarders running (`scratch/webfwd/sandbox-web-forward.sh`) for
  browser checks; API checks use `incus exec <hub> curl` directly

---

## Step-by-Step Workflow

### Step 1: Inventory and power state

```bash
~/repos/aitbc-sandbox/test/sandbox-power.sh status
```

**Expected**: one or two meshes RUNNING (normally just `test`), the
rest STOPPED. Record which.

### Step 2: Switch meshes and verify bring-up

```bash
~/repos/aitbc-sandbox/test/sandbox-power.sh status
# `only` stops every mesh it does NOT name — under the parallel-mesh
# rule (18 Dec: at most two meshes run; 19 Dec: meshes may run in
# parallel), name the scenario mesh plus any mesh that must stay up.
# `test` is the normal resting mesh with standing timers — the usual
# case keeps it running. If test should stop too (quiet-host leg, no
# open timers), drop it from the name list: `only drill2`.
~/repos/aitbc-sandbox/test/sandbox-power.sh only test drill2
# wait ~60-90s for units, then:
sudo -n incus exec aitbc-drill2-hub -- bash -c \
  'systemctl list-units "aitbc-*" --state=failed --no-legend | wc -l'
```

> **Sandbox lock (#4828):** `only`/`start`/`stop` take a host-wide mesh
> lock — `sandbox-lock: REFUSED` means another session holds the mesh
> (holder pid + purpose are printed), not a bug. Wait or coordinate;
> override deliberately via `AITBC_SANDBOX_LOCK_OVERRIDE=1` or
> `~/repos/aitbc-sandbox/test/sandbox-lock.sh break` (recorded).
> Canonical semantics: `~/repos/aitbc-sandbox/test/mesh-lifecycle-playbook.md` §2.

**Expected**: 0 failed units; `curl http://127.0.0.1:8202/rpc/head`
answers inside the hub. Chain `aitbc-drill-1` (fresh genesis).

### Step 3: Service-plane parity on the switched mesh

```bash
HUB=aitbc-drill2-hub
for u in / /explorer-api/api/chain/head /exchange-api/orderbook \
         /v1/reputation/metrics /v1/market/status /v1/bridge/status \
         /c/health; do
  sudo -n incus exec $HUB -- curl -s -o /dev/null -w "$u %{http_code}\n" \
    --max-time 8 http://127.0.0.1$u
done
```

**Expected**: all 200 (agents directory may be 401 — auth required is
correct on newer builds). A 502/404 on a dynamic route is a provisioning
regression, not a chain problem.

### Step 4: Alert baseline

```bash
sudo -n incus exec aitbc-drill2-hub -- curl -s \
  http://127.0.0.1:8100/api/alerts | python3 -m json.tool
```

> **Dead-rule reseed (#4826):** the hub's dead-rule ignore-env
> regenerates on every power-up — `aitbc_dead_rule_metric` deltas in
> the seeded-ignore class are expected across cycles, not findings. A
> finding is a NEW firing alert outside that class. See
> `~/repos/aitbc-sandbox/test/mesh-lifecycle-playbook.md` §4.

**Expected**: `prometheus_ok: true`. Record firing/pending — a fresh
mesh should show only transient classes (EscrowResidueCheckStale until
the hourly collector ticks, post-restart catch-up noise).

### Step 5: Inject a follower fault

```bash
sudo -n incus stop aitbc-drill2-n3 --project raid1
# wait ~2-3 evaluation windows (15s scrape + pending/firing durations)
sudo -n incus exec aitbc-drill2-hub -- curl -s \
  http://127.0.0.1:8100/api/alerts | \
  python3 -c 'import json,sys; d=json.load(sys.stdin); \
print([a["alertname"] for a in d["firing"]+d["pending"]])'
```

**Expected**: `ServiceDown` (n3 :8202) and/or `SyncLagHigh` appear for
node `n3`. If nothing fires within ~5 min, the alert contract on this
mesh is broken — that itself is a finding.

### Step 6: Verify alert resolution

```bash
sudo -n incus start aitbc-drill2-n3 --project raid1
# wait for the node to rejoin (journal: sync resumes, height reconverges)
sudo -n incus exec aitbc-drill2-hub -- curl -s \
  http://127.0.0.1:8100/api/alerts | \
  python3 -c 'import json,sys; d=json.load(sys.stdin); \
print("firing:",[a["alertname"] for a in d["firing"]])'
```

**Expected**: n3's alerts clear once it reconverges; unrelated alerts
may persist — distinguish by `labels.node`.

### Step 7: Divergence detection and recovery (conditional)

If a forked node exists (drill2-r1 / #4288 — r1 is a **parked spare** since #4807: `sandbox-power.sh` never auto-starts it and Prometheus no longer scrapes it; relaunch it deliberately (`incus start aitbc-drill2-r1` + start its units) before running this leg):

```bash
# detect
sudo -n incus exec aitbc-drill2-r1 -- journalctl -u aitbc-blockchain-node \
  --no-pager -n 50 | grep -E "REJECTED|mismatch|missing_signature"
# heights
for c in hub n1 n2 n3 r1; do   # r1 only while the fork fixture is live
  sudo -n incus exec aitbc-drill2-$c -- \
    curl -s http://127.0.0.1:8202/rpc/head | python3 -c 'import json,sys;print(json.load(sys.stdin)["height"])'
done
```

**Expected**: r1 stuck at a fixed height with repeated state-root
mismatches while peers advance. **Diagnosis first** — a forked follower
is not always a consensus fork. The drill2-r1 case (#4288, resolved
7 Dec): the *serving* peer's store held degenerate tx rows
(`payload={}`, `envelope=null` — rejection stubs never backfilled on
confirm, #4289), so bulk sync delivered unsigned txs and r1's v9 rule
correctly rejected them. Check which peer the node syncs from
(`AITBC_SYNC_SOURCE`/`AITBC_SYNC_IMPORT_URL`/`DEFAULT_PEER_RPC_URL` in
`/etc/aitbc/blockchain.env`) and whether that peer's `chain.db` has
signed envelopes for the wedge-height txs (`sqlite3 chain.db "SELECT
envelope FROM \"transaction\" WHERE tx_hash='…'"`).

**Recovery**: repoint the sync env vars to a peer whose store carries
the signed envelopes (for drill2-r1: hub `.113` → n1 `.37`, staged
7 Dec — backup `/etc/aitbc/blockchain.env.bak-4288`), restart
`aitbc-blockchain-node`, verify reconvergence. Only if the wedge is a
genuine consensus-rule skew does the node need a code resync or
chain re-sync (force-sync leg, see S51 leg14 pattern) — and only then
consider retirement. Document which path applied.

### Step 8: Return to canonical state

```bash
~/repos/aitbc-sandbox/test/sandbox-power.sh only test
```

(sandbox lock applies — REFUSED = another holder, not a bug; see
`~/repos/aitbc-sandbox/test/mesh-lifecycle-playbook.md` §2)

**Expected**: test mesh RUNNING, the scenario mesh STOPPED; test hub
head advances on `aitbc-test-1`. The canonical test-only resting
state is restored (`only test` stops drill2/drill/fuzz — the meshes
this scenario drove — and never stops test itself).

---

## Expected Outcomes

- Mesh switching is verified reversible with zero failed units
- Service-plane parity confirmed on a non-test mesh
- Alert fire/resolve lifecycle demonstrated on a non-test mesh
- Divergence detection + recovery path exercised or honestly documented
- Canonical `test` state restored afterward

---

## Validation

```bash
# final state checks
~/repos/aitbc-sandbox/test/sandbox-power.sh status   # only test RUNNING
sudo -n incus exec aitbc-test-hub -- \
  curl -s http://127.0.0.1:8202/rpc/head              # height advancing
sudo -n incus exec aitbc-test-hub -- \
  curl -s http://127.0.0.1:8100/api/alerts | python3 -m json.tool
```

---

## Related Resources

- `AGENTS/sandbox.md` — topology, parallel-mesh (two-mesh) power rule, provisioning gotchas
- `AGENTS/alerts.md` — alert sweep procedure
- `AGENTS/mesh-heal-runbook.md` — chain.db/divergence recovery
- Issue #4288 — drill2-r1 forked-follower fixture
- Scenario 51 — multi-validator PoA soak (force-sync leg pattern)

---

*Last updated: 2026-12-20 (v1.1: parallel-mesh power rule replaces one-mesh-at-a-time (status-first, `only` names keep-alive meshes); #4942)*
*Version: 1.1*
