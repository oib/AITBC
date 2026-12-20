# Version-Skew & Upgrade Drills

**Level**: Advanced (operator/player lane — sandbox ops)
**Status**: runnable — per-container code sync is scriptable; drill2 is the preferred target (fresh chain, disposable)
**Prerequisites**: redacted-host Incus `raid1` project access; `~/repos/aitbc-sandbox/test/sandbox-power.sh`; `~/repos/aitbc-sandbox/test/mesh-code-sync-*.sh`; scenarios 91–94 understood
**Estimated Time**: 90–120 minutes (dominated by sync/restart windows)
**Last Updated**: 2026-12-06
**Version**: 1.0

**Legs**: 8

## Navigation Path

[Documentation Home](../README.md) > [Agent Scenarios](./README.md) > *You are here*

breadcrumb: Home > Scenarios > Version-Skew & Upgrade Drills

---

## Scenario Overview

Every other sandbox scenario assumes a uniform-code mesh. Production
never is: upgrades roll node-by-node, and a node that misses a window
runs stale consensus code against a moving chain. The #4288 incident
proved the failure mode is real — `aitbc-drill2-r1` ran older code for
three weeks, correctly rejected blocks the mesh sealed, and wedged at
height 7191 while its peers converged. The *product* bug behind it
(#4289, envelope-loss unservable txs) is still open.

This scenario makes version skew a **deliberate, reversible drill**:
pin one mesh node to an older commit, watch how the mesh and the
alerting surface respond, roll the skew forward/back, and verify the
heal procedure — all without touching the canonical `test` mesh's
evidence.

### Use Case

Before a real fleet upgrade, operators need answers: does a stale
follower alert loudly or silently? Does it wedge, lag, or fork? What
does the heal procedure actually require (resync? repoint? rebuild)?
S95 produces that evidence on disposable meshes.

### What You'll Learn

- How to pin a single sandbox node to a chosen commit
- Which alert classes fire on skew (and which stay silent — coverage gaps)
- Whether skew produces lag, rejection-wedge, or silent fork
- The heal decision tree: repoint sync source → resync code → rebuild
- Whether a skewed node can corrupt shared state (it must not)

---

## Prerequisites

### Knowledge Required

- `AGENTS/sandbox.md` — mesh table, parallel-mesh (two-mesh) power rule, code-sync scripts
- Scenario 91 step 7 — the diagnose-first divergence procedure
- Issues #4288 (forked follower), #4289 (envelope-loss bug) — the
  incident this scenario generalizes
- `AGENTS/dev-workflow.md` — release/tag conventions if you pick a tag pair

### Tools Required

- redacted-host shell; `git` in `/opt/aitbc` (commit archaeology), `curl`, `sqlite3` (read-only)
- `~/repos/aitbc-sandbox/test/sandbox-power.sh`
- `~/repos/aitbc-sandbox/test/mesh-lifecycle-playbook.md` — canonical mesh power-up/lock/alert-baseline semantics (#4835)
- `~/repos/aitbc-sandbox/test/mesh-code-sync-9f9881a02c-all.sh` (pattern
  for per-mesh code rollout — write a parameterized variant per leg)

### Setup Required

- Choose the **skew pair before starting** (step 2). Suggested default:
  current `origin/main` vs. a commit ~50–200 back *within the same
  chain.db schema window*. Adjacent release tags (e.g. `v0.29.0` →
  `v0.30.0`) are **too wide** — 1700 commits likely crosses state
  migrations; verify before using.
- Target mesh: **drill2** preferred (fresh chain `aitbc-drill-1`, own
  keys, r1 already proven healable). `drill` acceptable (clone chain).
  Never `test` — its evidence must stay canonical.
- Parallel-mesh rule applies (at most two meshes run): check
  `sandbox-power.sh status`, then `only` — it stops every mesh it does
  NOT name, so keep `test` alive with `only test drill2` unless test
  should stop too. Takes the sandbox lock (#4828): `sandbox-lock:
  REFUSED` = another session holds the mesh — wait or coordinate;
  override deliberately via `AITBC_SANDBOX_LOCK_OVERRIDE=1` or
  `~/repos/aitbc-sandbox/test/sandbox-lock.sh break` (recorded). See
  `~/repos/aitbc-sandbox/test/mesh-lifecycle-playbook.md` §2.

---

## Skew Safety Rules

- **Schema window check is mandatory**: before pinning, diff the skew
  window for chain.db/alembic migrations
  (`git log <old>..<new> -- '*alembic*' '*migration*' packages/py/aitbc-chain`).
  If a migration exists, the old code may not read the new db — either
  pick a smaller window or plan to wipe the skewed node's `data/` dir
  (it resyncs from peers; on drill meshes that is acceptable).
- **Never skew the hub/proposer first.** Pin a *follower* (n3 — r1 is a parked spare, see #4807).
  A stale proposer can seal blocks followers can't validate — that is
  a different, more dangerous drill (see "stretch" note in step 8).
- **One skewed node at a time.** Two stale nodes can form a stale
  minority that still gets slashed/rejected — interesting, but confounds
  the alert attribution. Graduate to it only after single-skew passes.
- **Everything is reversible**: the skewed node's checkout is restored
  by re-running the code-sync; its chain.db either stays valid (same
  schema window) or is rebuilt by resync. Snapshot nothing — drill
  meshes are disposable by design.
- **A skew break** = stale node silently producing invalid state, or
  the mesh failing to detect/reject it. Every break mints a Gitea
  finding citing S95.

---

## Step-by-Step Workflow

### Step 1: Version inventory baseline

Record what every container is actually running — "uniform" is a claim
to verify, not assume. Every mesh-code-sync / repo-ify run stamps three
markers (aitbc#4644, extended by aitbc#4660): `.deployed-sha` (the
target commit), `.deployed-tree` (a content hash of the real tree), and
`.deployed-expected` (the hash the canonical sha's own content produces
— tar members for overlay syncs, `git archive <sha>` for git checkouts,
both computed by `aitbc-sandbox/test/aitbc-tree-sync.py`). Identical
`.deployed-tree` values prove the mesh is *consistent*; `.deployed-tree`
equal to `.deployed-expected` proves each node is *correct* — the tree on
disk is the tree the canonical sha declares. The tree-sync helper exits
non-zero on a mismatch, so a bad extract fails the sync instead of
stamping it. `.deployed-sha` alone was forged by a tar overlay in the
S95 first run (marker said `9f9881a02c`, trees ran ~`160116e63d`
content):

```bash
for c in aitbc-drill2-hub aitbc-drill2-n1 aitbc-drill2-n2 aitbc-drill2-n3; do
  echo "== $c"; sudo -n incus exec $c -- bash -c \
    'cat /opt/aitbc/.deployed-sha /opt/aitbc/.deployed-tree /opt/aitbc/.deployed-expected 2>/dev/null; \
     cd /opt/aitbc && git rev-parse --short HEAD 2>/dev/null || true'
done
```

All four `.deployed-tree` values (r1 excluded — parked spare, #4807) must be **identical** AND equal to
each node's `.deployed-expected` before the drill starts (the 8
renderer-owned `website/` files are excluded from the hash, so hub
branding does not skew it; `.deployed-expected` may read
`unavailable` on meshes synced before aitbc#4660 — treat those nodes
as consistency-verified only). If the trees differ, the mesh is
already skewed — stop and heal before drilling.

Cross-check with a discriminating module — pick a file that actually
changed inside your skew window, not a stable one. `v9_policy.py` is
byte-identical across wide commit ranges and proves nothing:

```bash
cd /opt/aitbc && git diff --name-only <OLD>..<NEW> \
  -- apps/blockchain-node/src/aitbc_chain/ | head -5
# e.g. app.py changed between 9f9881a02c and 160116e63d — hash it per node:
for c in aitbc-drill2-hub aitbc-drill2-n1 aitbc-drill2-n2 aitbc-drill2-n3; do
  printf '%s ' "$c"; sudo -n incus exec $c -- sha256sum \
    /opt/aitbc/apps/blockchain-node/src/aitbc_chain/app.py | cut -c1-16
done
```

(Drill containers may be tar-provisioned or git checkouts — the marker
files are the version source of truth either way. On meshes synced
before aitbc#4644, `.deployed-tree` may be absent; before aitbc#4660,
`.deployed-expected` may be absent — re-run the tree-sync helper or
treat the inventory as unverified/consistency-only.)

### Step 2: Choose and validate the skew pair

```bash
cd /opt/aitbc && git fetch origin -q
# candidate old commit ~100 back:
OLD=$(git rev-parse origin/main~100)
git log --oneline $OLD..origin/main -- \
  '*/alembic/*' '*migration*' 'packages/py/aitbc-chain' \
  'apps/blockchain-node/src/aitbc_chain' | head -20
```

Pick `OLD` such that the window contains **consensus-rule-relevant**
changes (grep the log for `v9`, `signature`, `consensus`, `block_version`,
`nonce`) but **no state migrations**. If you want a heavier drill,
bracket a known rule change — e.g. find the commit that introduced the
v9 signature enforcement and skew across it.

**Unit-drift pre-flight (required).** The `aitbc-*.service` units are
symlinks into the checkout, so a `.service` change inside the window can
strand an `ExecStart`/`ExecStartPre` path on one side of the skew —
aitbc#4662: `dddfd2a4d3` (#4510) introduced
`apps/blockchain-node/scripts/run-rpc.sh`, and pinning across it left
`aitbc-blockchain-rpc` failing 203/EXEC for the whole drill window.
Check the window before choosing `OLD`:

```bash
git diff --name-only $OLD..origin/main -- '*.service'
```

For every changed unit, confirm each absolute `ExecStart`/`ExecStartPre`
target exists in **both** trees (`git show $OLD:<unit>` vs the working
tree), or plan to re-pin/relink at the boundary per step 3. A window
that only touches `.py` files is the safest drill.

### Step 3: Pin the follower

Roll `OLD` onto `aitbc-drill2-n3` only, using the same mechanism the
code-sync scripts use (git fetch+checkout inside the container, or the
tar rollout — match how that container was provisioned).

**Reload systemd before restarting — every pin, every direction.** The
units are symlinks into `/opt/aitbc`, so a checkout that changes a
`.service` file changes what the unit *says*, but systemd caches unit
definitions until `daemon-reload`. Without it, systemd keeps executing
the *previous* tree's `ExecStart` — which is how #4662's rpc unit stayed
dead: the cached unit still named `run-rpc.sh`, a file the pinned tree
did not contain. After checkout, before any restart:

```bash
sudo -n incus exec aitbc-drill2-n3 -- systemctl daemon-reload
# fail fast if a unit's ExecStart target is absent from the pinned tree
sudo -n incus exec aitbc-drill2-n3 -- bash -c '
  systemctl list-unit-files "aitbc-*" --no-legend --plain | awk "{print \$1}" | \
  while read -r u; do
    systemctl cat "$u" | sed -n "s/^ExecStart[A-Za-z]*=//p" | \
      awk "{print \$1}" | sed "s/^[-:@+!]//" | while read -r p; do
        case "$p" in /*) [ -e "$p" ] || echo "MISSING: $u -> $p";; esac
      done
  done'
```

If the check prints `MISSING` lines, do not restart — re-pin to a
commit whose units resolve, or (if the units are copies rather than
symlinks — `AitbcUnitFileCopied` would be firing) re-run
`scripts/utils/link-systemd.sh` inside the container so the links track
the pinned tree, then `daemon-reload` again. Then restart
`aitbc-blockchain-node` + `aitbc-blockchain-rpc` on n3:

```bash
sudo -n incus exec aitbc-drill2-n3 -- systemctl restart \
  aitbc-blockchain-node aitbc-blockchain-rpc
```

### Step 4: Observe the skew window (15–30 min)

Watch three surfaces:

```bash
# heights — does n3 keep up, lag, or wedge?
for i in 1 2 3; do
  sudo -n incus exec aitbc-drill2-hub -- curl -s http://127.0.0.1:8202/rpc/head | python3 -c 'import json,sys;print("hub",json.load(sys.stdin)["height"])'
  sudo -n incus exec aitbc-drill2-n3  -- curl -s http://127.0.0.1:8202/rpc/head | python3 -c 'import json,sys;print("n3 ",json.load(sys.stdin)["height"])'
  sleep 60
done
# alerts
sudo -n incus exec aitbc-drill2-hub -- curl -s \
  http://127.0.0.1:8100/api/alerts | python3 -m json.tool | head -80
# n3 journal for rejections
sudo -n incus exec aitbc-drill2-n3 -- journalctl -u aitbc-blockchain-node \
  --since "15 min ago" --no-pager | grep -iE 'reject|invalid|version|signature' | tail -20
```

> **Dead-rule reseed (#4826):** the hub's dead-rule ignore-env
> regenerates on every power-up — `aitbc_dead_rule_metric` deltas in
> the seeded-ignore class are expected across cycles, not skew
> findings. See `~/repos/aitbc-sandbox/test/mesh-lifecycle-playbook.md` §4.

**Record the skew signature**: lag-only (`SyncLagHigh`), rejection
(`V9ShadowRejection`-class), silent divergence (height advances but
state differs — check via a state-root or balance probe), or clean
absorption (small skew inside tolerance — also a valid result).

### Step 5: Alert attribution audit

List every firing/pending alert and classify: does it name n3? Does any
alert fire on the *healthy* nodes instead (misattribution = finding)?
Does anything fire that S92's fault map doesn't predict? An alert that
*should* fire but doesn't (e.g. skewed node produces invalid blocks and
nothing complains) is the most valuable finding this scenario can
produce — silent consensus divergence is the nightmare case.

### Step 6: Heal — roll the skew forward

Restore n3 to `origin/main` code and restart — same pin procedure as
step 3: checkout → `daemon-reload` → ExecStart-target check → restart
(the restore changes `.service` files too, so the reload is not
optional). Verify:

- n3 reconverges to mesh head without manual sync-source repointing
  (if it wedged on unservable txs, that's #4289 live — apply the
  S91-step-7 diagnose-first procedure: check which peer it syncs from
  and whether that peer serves signed envelopes)
- All skew alerts resolve within their evaluation windows
- No residual journal errors on n3 post-heal

### Step 7: Reverse skew — stale proposer (stretch — sandbox operator role permitted)

The dangerous direction: pin the **hub** (proposer) to `OLD` while
followers run current. If the skew window includes a consensus-rule
change, the stale proposer may seal blocks the new-code followers
reject — a live fork attempt. This is the highest-value drill and the
highest risk: run it only on drill2 — the 14 Dec 2026 operator word
grants the player lane operator role inside sandbox meshes, so the
sign-off is satisfied for sandbox runs (production pins still need the
operator) — and be ready to restore hub code + force resync on all
followers.
Expected good outcome: followers reject, alerts fire, hub's invalid
blocks never reach finality, mesh self-heals when hub is updated.
Record exactly what the alert surface shows during the window.

Use the step-3 pin procedure verbatim (checkout → `daemon-reload` →
ExecStart-target check → restart). This is where aitbc#4662 happened:
the hub's `aitbc-blockchain-rpc` stayed dead for the whole window
because the pinned tree predated `run-rpc.sh` — run the step-2
unit-drift pre-flight before choosing `OLD` here, since the proposer
pin is the one most likely to cross a unit-file change.

### Step 8: Findings and restore

- Every break → Gitea issue (`kind/bug`, `area/blockchain-node` or
  `area/monitoring`, `mark/sandbox`, `mark/scenario`), citing S95.
- Restore uniform code on all drill2 containers (re-run the mesh
  code-sync), `daemon-reload`, restart, verify all heads converged, 0
  failed units, and re-run the step-1 marker check — every
  `.deployed-tree` identical and equal to `.deployed-expected` again
  before powering down.
- `sandbox-power.sh only test` (sandbox lock applies — REFUSED =
  another holder; see `~/repos/aitbc-sandbox/test/mesh-lifecycle-playbook.md` §2);
  confirm test RUNNING, head advancing.

---

## Expected Outcomes

- A documented skew signature for the chosen window: lag / rejection /
  silent-divergence / clean-absorption — with the alert names that
  fired (or the proof that none did)
- Alert-attribution audit: every alert correctly names the skewed node
- Heal procedure validated end-to-end (or a minted finding where it
  isn't)
- Optional stretch: stale-proposer fork attempt evidence
- Uniform drill2 restored; canonical `test` state restored

## Validation

```bash
~/repos/aitbc-sandbox/test/sandbox-power.sh status     # only test RUNNING
sudo -n incus exec aitbc-test-hub -- \
  curl -s http://127.0.0.1:8202/rpc/head                # advancing
sudo -n incus exec aitbc-test-hub -- bash -c \
  'systemctl list-units "aitbc-*" --state=failed --no-legend | wc -l'  # 0
```

Evidence convention: `~/windsurf/aitbc/scenarios/evidence/95/` —
`step1-inventory.txt`, `step2-window.txt`, `step3-pin.txt`,
`step4-observe.txt`, `step5-alerts.txt`, `step6-heal.txt`,
`step7-proposer.txt` (if run), `FINDINGS.md` if breaks found.

---

## Related Resources

- `AGENTS/sandbox.md` — mesh table, code-sync scripts, parallel-mesh (two-mesh) power rule
- `AGENTS/mesh-heal-runbook.md` — poisoned mempool / diverged sealed
  block procedures this drill exercises
- Scenario 91 step 7 — diagnose-first fork recovery
- Issue #4288 — the real three-week skew incident (r1)
- Issue #4289 — `ENVELOPE-LOSS-UNSERVABLE-TX-1` (open; skew is the
  trigger condition)
- `docs/releases/` — release notes for picking skew pairs across a
  documented upgrade

---

*Last updated: 2026-12-20 (v1.1: parallel-mesh power rule replaces one-mesh rule (status-first, `only test drill2` keeps test running); #4942)*
*Version: 1.1*
