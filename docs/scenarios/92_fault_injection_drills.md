# Fault-Injection & Recovery Drills

**Level**: Advanced (operator/player lane — sandbox ops)
**Status**: runnable — drill mesh carries the full service plane + per-mesh Prometheus since 6 Dec 2026
**Prerequisites**: redacted-host Incus `raid1` project access; `~/repos/aitbc-sandbox/test/sandbox-power.sh`; scenario 91 played or its mesh-switching steps understood
**Estimated Time**: 45 minutes core legs; +25 minutes if the optional quorum leg runs
**Last Updated**: 2026-12-22
**Version**: 1.1

**Legs**: 8 (7 core + 1 optional)

## Navigation Path

[Documentation Home](../README.md) > [Agent Scenarios](./README.md) > *You are here*

breadcrumb: Home > Scenarios > Fault-Injection & Recovery Drills

---

## See Also

- **Previous Scenario**: [Scenario 91 Mesh Resilience & Alert Contract](./91_mesh_resilience.md)
- **Related**: `AGENTS/sandbox.md`, `AGENTS/alerts.md`, [Scenario 51](./51_multi_validator_poa_soak.md) (force-sync pattern)

---

## Scenario Overview

Scenario 91 proved the alert contract *observes* a real fault (a stopped
follower). This scenario plays the other direction: **inject** faults on a
disposable mesh and verify each one is detected by the right alert, at the
right severity, on the right node — then verify clean recovery. It is the
sandbox's chaos-engineering lane: every drill mesh exists so the canonical
`test` mesh evidence is never contaminated.

Primary target is **drill-mesh-1** (`aitbc-drill-*`, clone of the test
mesh, 4 validators, full monitoring). `fuzz` supports only the
single-node legs (service kill, crash-loop); `drill2` is avoided while
#4288 (r1 fork) is unresolved — its rejection spam would mask injected
signals.

### Use Case

Before trusting alerts on any mesh, operators need evidence that each
alert class actually fires under a known fault and resolves afterward —
and that *unscraped* services honestly produce **no** `ServiceDown`
(coverage boundary, not silent failure). This scenario produces that
evidence per mesh.

### What You'll Learn

- The scrape/alert coverage map: which units and ports Prometheus watches
- Alert timing budgets: `for:` durations + 5-min journal-collector lag
- Recovery verification: reconvergence height, `systemctl reset-failed`,
  env-file restore discipline
- Quorum arithmetic: how many validators must die before `ChainHeadStalled`

---

## Prerequisites

### Knowledge Required

- `AGENTS/sandbox.md` — topology, parallel-mesh (two-mesh) power rule, drill mesh notes
- `AGENTS/alerts.md` — alert classes and sweep procedure
- Scenario 91 — mesh switching and the alerts API

### Tools Required

- redacted-host shell (runs on the IDE host, not inside a node)
- `curl`, `python3 -m json.tool`
- `~/repos/aitbc-sandbox/test/sandbox-power.sh`
- `~/repos/aitbc-sandbox/test/mesh-lifecycle-playbook.md` — canonical mesh power-up/lock/alert-baseline semantics (#4835)

### Setup Required

- Drill mesh provisioned (service plane + monitoring, done 6 Dec)
- `VALIDATOR_SET` readable inside the hub:
  `sudo -n incus exec aitbc-drill-hub -- grep VALIDATOR_SET /etc/aitbc/blockchain.env`

---

## Fault → Alert Map

Read this before starting; every leg asserts against it.

| # | Injection | Expected alert(s) | Severity | Rough time-to-fire |
|---|-----------|-------------------|----------|--------------------|
| 2 | `systemctl stop aitbc-market` on hub | `ServiceDown` (instance = market :8102) | critical | ~5 min |
| 3 | `incus stop aitbc-drill-n3` | `ServiceDown` ×3 for n3 (rpc :8202, node :9009, node-exporter :9100) | critical | ~5 min |
| 4 | Bad env value → crash-loop | `AitbcUnitCrashLooping` + likely `ServiceDown` + `AITBCJournalErrors` | critical/warning | ~10 min (5-min collector + 5-min `for:`) |
| 5 | `systemctl stop aitbc-blockchain-explorer` on hub | **none** — :8100 is not scraped (coverage boundary) | — | n/a |
| 6 | Stop quorum-breaking validator count | `ServiceDown` per stopped node, then `ChainHeadStalled` once head freezes 15 min | critical | ~20 min |

Scrape interval is 15 s, evaluation 15 s. Journal-derived alerts
(`AITBCJournal*`, `AitbcUnitCrashLooping`, `AitbcSystemdUnitFailed`)
add up to one collector period (~5 min) on top of their `for:` duration.

---

## Step-by-Step Workflow

### Step 1: Baseline

```bash
~/repos/aitbc-sandbox/test/sandbox-power.sh status
# `only` stops every mesh it does NOT name — under the parallel-mesh
# rule (18 Dec: at most two meshes run; 19 Dec: meshes may run in
# parallel), name the scenario mesh plus any mesh that must stay up.
# `test` is the normal resting mesh with standing timers — the usual
# case keeps it running. If test should stop too (quiet-host leg, no
# open timers), drop it from the name list: `only drill`.
~/repos/aitbc-sandbox/test/sandbox-power.sh only test drill
sleep 90   # units + scrapes settle

# convergence: all node heights equal
for c in hub n1 n2 n3; do
  sudo -n incus exec aitbc-drill-$c -- \
    curl -s http://127.0.0.1:8202/rpc/head | \
    python3 -c 'import json,sys;print(json.load(sys.stdin)["height"])'
done

# alert baseline
sudo -n incus exec aitbc-drill-hub -- curl -s \
  http://127.0.0.1:8100/api/alerts | python3 -m json.tool
```

> **Sandbox lock (#4828):** `sandbox-lock: REFUSED` means another
> session holds the mesh — wait or coordinate; override deliberately
> via `AITBC_SANDBOX_LOCK_OVERRIDE=1` or
> `~/repos/aitbc-sandbox/test/sandbox-lock.sh break` (recorded).
> Canonical semantics: `~/repos/aitbc-sandbox/test/mesh-lifecycle-playbook.md` §2.

> **Dead-rule reseed (#4826):** the hub's dead-rule ignore-env
> regenerates on every power-up — `aitbc_dead_rule_metric` deltas in
> the seeded-ignore class are expected across cycles, not baseline
> findings. See `~/repos/aitbc-sandbox/test/mesh-lifecycle-playbook.md` §4.

**Expected**: 0 failed units, heights converged, `prometheus_ok:true`.
Record firing/pending — transient post-restart classes are acceptable;
note them so later legs can distinguish new alerts from baseline noise.

### Step 2: Hub service kill (market)

```bash
sudo -n incus exec aitbc-drill-hub -- systemctl stop aitbc-market
# market listens on :8102 — a scraped hub-service target
```

Wait ~6 min, then:

```bash
sudo -n incus exec aitbc-drill-hub -- curl -s \
  http://127.0.0.1:8100/api/alerts | \
  python3 -c 'import json,sys;d=json.load(sys.stdin);\
print("firing:",[(a["alertname"],a.get("labels",{}).get("instance","")) for a in d["firing"]])'
```

**Expected**: `ServiceDown` firing with `instance` containing `:8102`.
The chain itself is unaffected — market is a service-plane app, not a
validator.

```bash
# recovery — step 4's crash-loop leg needs market running, not leftover-down
sudo -n incus exec aitbc-drill-hub -- systemctl start aitbc-market
sudo -n incus exec aitbc-drill-hub -- systemctl is-active aitbc-market   # → active
```

`ServiceDown` resolves within one or two evaluation windows once the unit
is healthy and scrapes resume; proceed when it has cleared (or note the
lag and distinguish it from step 4's fresh alert).

### Step 3: Follower container stop (n3)

```bash
sudo -n incus stop aitbc-drill-n3 --project raid1
# wait ~6 min, check alerts again
```

**Expected**: `ServiceDown` for n3's three scrape targets (rpc `:8202`,
node `:9009`, node-exporter `:9100` — all labelled `node: n3`). Chain
keeps producing (PBFT tolerates one fault of four); `ChainHeadStalled`
must NOT fire. If it does, quorum arithmetic is wrong — record actual
`VALIDATOR_SET` size.

### Step 4: Crash-loop injection (bad env value)

Pick a non-consensus hub service — `aitbc-market` again is fine (it was
restarted clean in step 2's recovery; do step 5's explorer probe first if
you want market untouched).

```bash
HUB=aitbc-drill-hub
sudo -n incus exec $HUB -- bash -c '
  cp /etc/aitbc/aitbc-market.env /etc/aitbc/aitbc-market.env.drillbak
  echo "MARKET_BIND_PORT=not-a-port" >> /etc/aitbc/aitbc-market.env
  systemctl restart aitbc-market'
sleep 30
sudo -n incus exec $HUB -- systemctl status aitbc-market --no-pager | head -12
```

**Expected**: the unit fails to bind/parse and `Restart=on-failure`
(`RestartSec=10`) re-fails it — `NRestarts` climbs. After ~3 restarts
the journal collector's crash-loop flag sets; the alert fires within
~10 min total. `ServiceDown` on `:8102` also fires.

```bash
# restore — ALWAYS restore before moving on
sudo -n incus exec $HUB -- bash -c '
  mv /etc/aitbc/aitbc-market.env.drillbak /etc/aitbc/aitbc-market.env
  systemctl reset-failed aitbc-market
  systemctl restart aitbc-market'
sudo -n incus exec $HUB -- systemctl is-active aitbc-market   # → active
```

**Expected**: alerts resolve within one or two evaluation windows after
the unit is healthy and collectors re-scan. If `AitbcUnitCrashLooping`
persists >10 min after a confirmed-active unit, the journal scan window
(15 min) still contains the fault — wait it out or note the lag.

### Step 5: Coverage-boundary probe (negative leg)

```bash
sudo -n incus exec aitbc-drill-hub -- systemctl stop aitbc-blockchain-explorer
# explorer serves :8100 — NOT in the prometheus scrape config
sleep 360   # > ServiceDown's 5m for-duration

# positive control: the service really is down (connection refused)
sudo -n incus exec aitbc-drill-hub -- curl -s -o /dev/null -w '%{http_code}' \
  --max-time 5 http://127.0.0.1:8100/api/alerts   # → 000

# negative assertion on an INDEPENDENT surface — Prometheus itself on
# :9090. Do NOT read :8100/api/alerts here: that endpoint is
# served by the stopped service and can only fail, proving nothing.
sudo -n incus exec aitbc-drill-hub -- curl -s \
  http://127.0.0.1:9090/api/v1/alerts | \
  python3 -c 'import json,sys;d=json.load(sys.stdin)["data"]["alerts"];\
print([(a["labels"].get("alertname"),a["labels"].get("instance",""),a["state"]) for a in d])'

sudo -n incus exec aitbc-drill-hub -- systemctl start aitbc-blockchain-explorer
```

**Expected**: `:8100` answers `000` (positive control — the service is
genuinely down) while the Prometheus alerts list shows **no**
`ServiceDown` for it — the explorer is unscraped, so nothing can alert on
it. This is the honest coverage boundary: the scraped set is rpc `:8202`,
node `:9009`, hub services `:8102/8104/8105/8106`, coordinator-api `:8203`,
node-exporter `:9100`. (Reading the alerts *through* the explorer's own
`:8100/api/alerts` endpoint would be circular — it dies with the
service; Prometheus `:9090` is the independent surface.) Journal-derived
alerts may still fire if the stop produces error lines — that is correct
behavior, note which fired.

### Step 6: Quorum-loss drill (OPTIONAL — ~20 min budget)

Only if steps 1–5 are clean and time allows.

```bash
# count validators — quorum = floor(2n/3)+1
sudo -n incus exec aitbc-drill-hub -- \
  grep -o '0x[0-9a-fA-F]\{40\}' /etc/aitbc/blockchain.env | sort -u | wc -l
```

For the drill mesh `VALIDATOR_SET` has 4 members → quorum 3 → stop **two**
validators (n2 + n3; n3 may already be stopped from step 3 — start it
first, then stop both):

```bash
sudo -n incus start aitbc-drill-n3 --project raid1   # if still stopped
sleep 60   # let n3 reconverge before the quorum test
sudo -n incus stop aitbc-drill-n2 --project raid1
sudo -n incus stop aitbc-drill-n3 --project raid1
# chain head should freeze within a few blocks; ChainHeadStalled needs
# 15 min frozen + 2m for: → check again in ~18 min
```

**Expected**: `ServiceDown` for both nodes quickly; `ChainHeadStalled`
firing on the surviving nodes' instances once the head has been frozen
15 min. Hub + n1 keep running but cannot reach quorum.

```bash
# recovery
sudo -n incus start aitbc-drill-n2 --project raid1
sudo -n incus start aitbc-drill-n3 --project raid1
# wait for reconvergence — heights equal again, alerts resolve
```

**Expected**: head resumes advancing within a few minutes of quorum
restoration; all alerts clear. If the head does NOT stall with 2 of 4
down, the mesh quorum is lower than assumed — record the actual
`VALIDATOR_SET` and amend the map.

### Step 7: Return to canonical state

```bash
~/repos/aitbc-sandbox/test/sandbox-power.sh only test
```

(sandbox lock applies — REFUSED = another holder, not a bug; see
`~/repos/aitbc-sandbox/test/mesh-lifecycle-playbook.md` §2)

**Expected**: test mesh RUNNING, the scenario mesh STOPPED; `aitbc-test-1`
head advancing; the canonical test-only resting state restored.

---

## Expected Outcomes

- Every injected fault produced its mapped alert(s) on the right node
- Recovery verified by reconvergence + alert resolution, not just
  `systemctl is-active`
- The unscraped-service boundary is documented with evidence (step 5)
- No residual state: env backup restored, `reset-failed` run, containers
  back at converged heights

## Validation

```bash
~/repos/aitbc-sandbox/test/sandbox-power.sh status        # only test RUNNING
sudo -n incus exec aitbc-test-hub -- \
  curl -s http://127.0.0.1:8202/rpc/head                   # height advancing
sudo -n incus exec aitbc-test-hub -- bash -c \
  'systemctl list-units "aitbc-*" --state=failed --no-legend | wc -l'  # 0
sudo -n incus exec aitbc-drill-hub -- bash -c \
  'ls /etc/aitbc/*.drillbak 2>/dev/null | wc -l'           # 0 (all restored)
```

---

## Related Resources

- `AGENTS/sandbox.md` — topology, parallel-mesh (two-mesh) power rule, drill mesh notes
- `AGENTS/alerts.md` — alert classes, known-noise list
- Scenario 91 — mesh resilience & alert contract (detection side)
- Scenario 51 — multi-validator PoA soak (leg 14 force-sync pattern)
- `~/repos/aitbc-sandbox/test/drill-monitoring-provision.sh` — the scrape
  config this scenario's coverage map is derived from
- Issue #4288 — drill2-r1 fork (why drill2 is excluded from this scenario)

---

*Last updated: 2026-12-22 (header/footer sync; See Also)*
*Version: 1.1*
