# Cross-Mesh Parity Audit

**Level**: Advanced (operator/player lane — sandbox ops)
**Status**: runnable — all four meshes carry the full service plane + per-mesh Prometheus since 6 Dec 2026
**Prerequisites**: redacted-host Incus `raid1` project access; `~/repos/aitbc-sandbox/test/sandbox-power.sh`; scenarios 91–92 understood (mesh switching, alert map)
**Estimated Time**: 45–60 minutes (four sequential mesh boots)
**Last Updated**: 2026-12-06
**Version**: 1.0

**Legs**: 8

## Navigation Path

[Documentation Home](../README.md) > [Agent Scenarios](./README.md) > *You are here*

breadcrumb: Home > Scenarios > Cross-Mesh Parity Audit

---

## Scenario Overview

The sandbox now has four meshes with deliberately different substrates:

| mesh | containers | chain id | genesis | validators | role |
|------|-----------|----------|---------|-----------|------|
| `test` | hub, n1–n3, shop, drill(spare) | `aitbc-test-1` | original | 4 (hub,n1,n2,n3) | canonical — evidence lives here |
| `drill` | hub, n1–n3 | `aitbc-test-1` | **clone** of test | 4 (same keys) | disposable clone |
| `drill2` | hub, n1–n3, r1 | `aitbc-drill-1` | **fresh** | 4 (own keys) + r1 diverged | fresh-genesis + fork fixture |
| `fuzz` | single node | `aitbc-fuzz-1` | fresh | 1 | financial state-machine target |

This scenario runs the **same operational probes on each mesh** and
compares the results. Its purpose is detecting *hidden state
dependence*: a check that passes on `test` because of 22k blocks of
accumulated fixtures may fail on a fresh chain — and that difference is
a finding, not noise. It is also the fixture-gap census: which wallets,
services, and data each mesh actually has.

### Use Case

Operators need to know which scenario legs are substrate-independent
(portable across meshes) and which silently depend on test-mesh state.
Parity evidence decides where future scenarios can run without
re-seeding.

### What You'll Learn

- The per-mesh substrate matrix (chain id, validators, fixtures)
- Which service-plane surfaces are truly portable
- Where wallet/fixture gaps live per mesh
- How to tell "expected substrate difference" from a real parity break

---

## Prerequisites

### Knowledge Required

- `AGENTS/sandbox.md` — mesh table, port map, provisioning notes
- Scenarios 91–92 — `sandbox-power.sh only`, alerts API, fault map

### Tools Required

- redacted-host shell; `curl`, `python3 -m json.tool`
- `~/repos/aitbc-sandbox/test/sandbox-power.sh`
- `~/repos/aitbc-sandbox/test/mesh-lifecycle-playbook.md` — canonical mesh power-up/lock/alert-baseline semantics (#4835)

### Setup Required

- All meshes provisioned (service plane + monitoring, done 6 Dec)
- Forwarders running for browser spot-checks (`18080`–`18083`); all API
  checks below run via `incus exec` inside the hub — no forwarder needed

---

## Parity Rules

Before starting, fix the comparison contract:

- **Portable surfaces** must return identical *shapes* and status codes
  on every mesh: the seven-endpoint service smoke, the alerts API
  envelope, wallet-registry listing.
- **Content may differ legitimately**: heights, balances, chain ids,
  validator counts, history depth, alert *contents* (drill2's r1).
- **A parity break** = same probe, different *shape*/status/error class
  with no substrate explanation. Every break gets a Gitea finding row
  citing S93 — do not explain it away in the run log.
- Meshes boot under the parallel-mesh rule (at most two running).
  `test` stays up throughout as the live baseline; add each drill
  mesh with `only test <mesh>` (or stop test first with bare
  `only <mesh>` if a quiet host matters for a leg). Order suggestion:
  `test → drill → drill2 → fuzz`.

---

## Step-by-Step Workflow

### Step 1: Build the substrate matrix

> Each mesh switch uses `sandbox-power.sh only <mesh> [<mesh>]` (per
> S91/S92) and takes the sandbox lock (#4828): `sandbox-lock: REFUSED`
> means another session holds the mesh — wait or coordinate; override
> deliberately via `AITBC_SANDBOX_LOCK_OVERRIDE=1` or
> `~/repos/aitbc-sandbox/test/sandbox-lock.sh break` (recorded). See
> `~/repos/aitbc-sandbox/test/mesh-lifecycle-playbook.md` §2.
>
> **Parallel-mesh rule (19 Dec):** up to two meshes may run at once, but
> `only` stops every mesh it does not name — keep `test` (or any mesh
> with open work) running by naming it: `only test <mesh>` instead of
> bare `only <mesh>`.

For each mesh, when it is running, record:

```bash
sudo -n incus exec <hub> -- curl -s http://127.0.0.1:8202/rpc/network-info | python3 -m json.tool
sudo -n incus exec <hub> -- curl -s http://127.0.0.1:8202/rpc/head | python3 -c 'import json,sys;print(json.load(sys.stdin)["height"])'
sudo -n incus exec <hub> -- grep VALIDATOR_SET /etc/aitbc/blockchain.env | grep -o '0x[0-9a-fA-F]\{40\}' | sort -u | wc -l
```

Fill in: chain id, height, validator count. `fuzz` has no `n1..n3` —
its matrix row is single-node by design.

### Step 2: Service-plane smoke per mesh

```bash
HUB=<hub-container>
for u in / /explorer-api/api/chain/head /exchange-api/orderbook \
         /exchange-api/trades /v1/reputation/metrics /v1/market/status \
         /v1/bridge/status /c/health; do
  sudo -n incus exec $HUB -- curl -s -o /dev/null -w "$u %{http_code}\n" \
    --max-time 8 http://127.0.0.1$u
done
```

**Expected parity**: identical status vectors on all four meshes.
Known-acceptable deltas: `/v1/agents/directory` may be 401 (newer builds)
or 404 (older agent-coordinator) — record which per mesh; it is a
*version* difference, not a parity break. Any 5xx or unexpected 404 on
the seven core routes is a finding.

### Step 3: Economic probe per mesh

```bash
HUB=<hub-container>
sudo -n incus exec $HUB -- bash -c '
  KEY=$(grep ^WALLET_API_KEY= /etc/aitbc/aitbc-wallet.env | cut -d= -f2)
  curl -s -H "X-API-Key: $KEY" http://127.0.0.1:8108/v1/wallets' \
  | python3 -m json.tool | head -40
```

**Expected**: `test` and `drill` return the seeded registry
(`wallet-registry-seed.sh` ran on test; drill cloned the envs — verify
whether the *service keystore* was also cloned or needs re-seeding).
`drill2`/`fuzz` may return an empty registry — **that is a fixture gap
to record, not a failure**. If wallets exist on a mesh, read one
balance via the wallet API and confirm the shape matches across meshes.

Optional paid leg (only where a funded wallet exists): send the minimum
dust transfer via `aitbc wallet send` inside the hub container and
confirm it seals + appears in explorer. Sandbox AIT is chain-local —
record spend in the run log, not the fleet spend-table.

### Step 4: Alert-surface parity

```bash
sudo -n incus exec $HUB -- curl -s \
  http://127.0.0.1:8100/api/alerts | python3 -m json.tool
```

> **Dead-rule reseed (#4826):** each hub's dead-rule ignore-env
> regenerates on every power-up — `aitbc_dead_rule_metric` deltas in
> the seeded-ignore class are expected across cycles and *between*
> meshes seeded at different times, not parity breaks. See
> `~/repos/aitbc-sandbox/test/mesh-lifecycle-playbook.md` §4.

**Expected parity**: `prometheus_ok:true` and identical envelope shape
on all meshes. **Expected content deltas** (record, don't flag):
drill2 carries `V9ShadowRejection`/`SyncLagHigh` on r1 (#4288); fresh
boots carry transient catch-up classes. An unexplained firing class on
one mesh only is a finding.

### Step 5: Consensus-topology check

- Validator count from step 1 vs. observed block production: `fuzz`
  (1 validator) should produce solo; the 4-validator meshes rotate
  proposers — spot-check via repeated `/rpc/head` samples or the
  explorer's block list proposer field.
- `drill` and `test` share chain id `aitbc-test-1` **and** validator
  keys — they are clones, not independent networks. Never peer them.
  The two-mesh rule permits them running simultaneously, which is
  safe only because the meshes sit on isolated incus bridges with no
  peering — do not add cross-mesh peers "for convenience".

### Step 6: Hidden-state-dependence probe

Pick three dynamic reads and compare *shape*, not content:

```bash
for u in /v1/market/status /v1/reputation/metrics \
         /explorer-api/api/chain/head; do
  sudo -n incus exec $HUB -- curl -s --max-time 8 http://127.0.0.1$u
  echo
done
```

**Expected**: same JSON keys/types on every mesh; values may be empty
(fresh meshes have no market history, no reputation). An endpoint that
returns data on `test` but *errors* (not empty) on `drill2`/`fuzz` is a
state-dependence finding — the service assumed fixtures that fresh
genesis lacks.

### Step 7: Record the parity matrix

Produce one table: rows = probes (substrate, 7-endpoint smoke, wallet
registry, alerts envelope, market/reputation shape), columns = meshes,
cells = result + delta classification (`identical` / `expected-substrate`
/ `version-delta` / **BREAK**).

### Step 8: Findings and restore

- Every BREAK → Gitea issue (`kind/bug` or `kind/gap`, `mark/sandbox`,
  `mark/scenario`), citing S93 and the mesh pair.
- `~/repos/aitbc-sandbox/test/sandbox-power.sh only test`
  (sandbox lock applies — REFUSED = another holder; see
  `~/repos/aitbc-sandbox/test/mesh-lifecycle-playbook.md` §2)
- Confirm test mesh RUNNING, head advancing, 0 failed units.

---

## Expected Outcomes

- A complete parity matrix for all four meshes in the run log
- Every difference classified: substrate-expected, version-delta, or
  minted finding
- Fixture-gap census: which meshes need `wallet-registry-seed.sh`
  (or an equivalent) before economic legs can run there
- Canonical `test` state restored

## Validation

```bash
~/repos/aitbc-sandbox/test/sandbox-power.sh status     # only test RUNNING
sudo -n incus exec aitbc-test-hub -- \
  curl -s http://127.0.0.1:8202/rpc/head                # advancing
sudo -n incus exec aitbc-test-hub -- bash -c \
  'systemctl list-units "aitbc-*" --state=failed --no-legend | wc -l'  # 0
```

---

## Related Resources

- `AGENTS/sandbox.md` — mesh table, provisioning, chain ids
- Scenarios 91–92 — mesh resilience, fault injection (the detection
  legs this audit complements)
- `~/repos/aitbc-sandbox/test/wallet-registry-seed.sh` — wallet fixture
  seeder (note: hardcodes `chain_id=aitbc-test-1`; drill2/fuzz need a
  parameterized variant before economic legs can run there)
- Issue #4288 — drill2-r1 fork (expected alert delta on drill2)

---

*Last updated: 2026-12-20 (v1.1: parallel-mesh rule: test stays up as baseline, `only test <mesh>` per switch; clone-safety note corrected (simultaneous running is safe on isolated bridges); #4942)*
*Version: 1.1*
