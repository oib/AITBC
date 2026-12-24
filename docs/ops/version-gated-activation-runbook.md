# Version-gated state-transition activation runbook (v21/v22 pattern)

> Generalizes the v14–v18 activation runbooks for the current
> `STATE_TRANSITION_V*_HEIGHT` mechanism. Live pins observed 2026-11-07
> (hub `/etc/aitbc/blockchain.env`): `V20_HEIGHT=18200`,
> `V21_HEIGHT=22000`, `V22_HEIGHT=20100`. Chain `bc-2`, head ~h20140 —
> **v22 activates at h20100 (already crossed); v21 arms at h22000**
> (~30h out at ~67s cadence).

## What a version gate is

`state_transition_vN_height` in `apps/blockchain-node/src/aitbc_chain/config.py`
(default `None` = unarmed). At/after the height, new apply/validate rules
activate **inside the same consensus transition** — every validator must
agree or `aux_state_root` diverges (v18 lesson: committed-set changes are
absolute-pin territory).

## Pinning model — cumulative, not independent (#3994)

`get_block_version_for_height` scans rungs v33→v3 and returns the
*highest* rung whose `STATE_TRANSITION_V<N>_HEIGHT` is set and ≤ the
block height. Rung N subsumes every lower rung, so:

- Only the highest reached pin determines the active rule set; lower pins
  are informational once a higher pin exists at or below their height.
- A lower pin at/above a higher pin's height is **masked** — it can never
  take effect (observed live: V28=46125 pinned during the #3983 wave while
  V29=34868 was already active).
- Startup logs a `STATE_TRANSITION_V<N>_HEIGHT=... is masked by ...`
  warning for explicitly pinned masked rungs (warn-only; it never refuses
  startup). Treat the warning as "this pin is dead config — remove it or
  confirm the higher pin is the intended activation".
- When scheduling rung N, check the fleet's existing pins first: if a
  higher rung is already pinned at or below your target height, rung N is
  already active — there is nothing to schedule.

## Pre-activation checklist (all five hosts)

1. Code carrying the rule is on `origin/main` and ff'd fleet-wide —
   `git log --oneline -1` identical on hub, hub1, node0, node1, node2.
2. `STATE_TRANSITION_VN_HEIGHT=<H>` present in `/etc/aitbc/blockchain.env`
   on **every** host, identical value — a mixed set applies different
   rules at the same height and forks.
3. Height H is comfortably ahead of current head (≥ several hours at
   observed cadence) so the env edit + serial restart wave completes
   before activation.
4. `fleet-config-check` / env drift check clean.
5. Restart wave per `fleet-wave-runbook.md`: hold-check each host,
   serial restarts, readback `ExecMainStartTimestamp`/`MainPID`,
   head-equality between hosts.
6. Pre-activation snapshot: latest `aitbc-backup.timer` generation < 26h
   old on every host (R13-00 verified daily coverage).
7. Re-render the public join file on every host that serves one (hub and
   hub1 today): `bash /opt/aitbc/scripts/genesis/render-bootstrap-env.sh`,
   then read back the *served* file —
   `curl -s https://<host>/agent/bootstrap.env` — and diff its
   `STATE_TRANSITION_V*_HEIGHT` lines against `/etc/aitbc/blockchain.env`;
   they must be identical. A joining node copies that file verbatim into
   its own canonical env, so a rung absent there is a rung the follower
   never resolves — it replays the activation under the old rules and
   forks (#5154: the file carried zero heights for two months after the
   renderer was fixed, because nothing made re-rendering part of the
   height-change procedure). This step applies to every pin change —
   arming, moving, or removing a height.

## At activation

- Watch head cross H; verify block production continues (no stall, no
  fork — compare block hashes across hosts at H and H+5).
- Verify the new rule's observable behavior on a canary tx where one
  exists (e.g. v21 agent-spend session grant path).
- Confirm `aux_state_root` agreement — any mismatch = mixed-fleet bug,
  halt and reconcile before further txs.

## Abort / rollback

- **Before H**: remove/adjust the env pin and re-wave if needed — code
  without the height stays dormant (rules are height-gated, not
  code-gated).
- **After H**: there is no clean rollback — activated consensus rules
  are in chain history. Forward-fix only; this is why the pre-checks
  exist. Do not attempt env rollback post-activation.
- `V13_HEIGHT_NOT_ARMED = 2**62` pattern exists for parking rules as
  dead code during development — not a post-activation tool.

## Special notes

- **v21 (AGENT-SPEND-B-1, #1142 + #1223 default-deny)**: session-bound
  senders must name a live `payload.session_id`; `AGENT_BOUND_ALLOWED_TX_TYPES`
  default-deny live since the #1223 wave. Activation at h22000 — verify
  the deny matrix behaves (unknown-type-with-value refused) immediately
  post-activation.
- **v22 (BOND-RELEASE-001, #1166/#1167)**: bond ownership/provider binding,
  3650-day lock ceiling (`PROTOCOL_MAX_LOCK_DURATION` compile-time —
  never env). Activated h20100 — confirm bond release/top-up edge cases
  post-activation.
- Island chains (`bc-2-island-1`, transitions=1) apply equivalent rules
  from genesis — out of scope for height pins.

## New-rung sequencing — deploy THEN pin, never inverted (the #5246 lesson)

Written after the 69650 incident (24 Dec 2026, #5246): a rung whose code is
not yet running fleet-wide must never be pinned first. The strict order:

1. **Land** the rung's code on main (validator-verified).
2. **Deploy** fleet-wide: ff all five checkouts, rolling restart, height
   continuity verified — the activation logic must be live in every
   running process before any height exists.
3. **Only then pin**: height = head + ~250 blocks (several hours at
   observed cadence), identical value in `/etc/aitbc/blockchain.env` on
   all five hosts, rolling restart, pin parity verified by env-hash and
   live-in-process reads.

Inverting 2/3 risks activation before the code runs everywhere — the
fork class, not a config detail.

**The implicit-activation pre-check (mandatory since #5246)**: before
pinning rung N, enumerate every lower rung and its fleet pin status.
Pins are cumulative — `version >= M` gates fire for every lower rung
whose semantics ride along. If a lower rung is unset, its semantics
activate implicitly at N's height: that must be a *recorded, deliberate*
decision, not a discovery. Since #5246 the startup validation warns for
exactly this shape (`STATE_TRANSITION_V<N>_HEIGHT is unset while
... is pinned`) — but the warning exists to *record* decisions, not to
make them. Parity across hosts is necessary but never sufficient:
uniformity makes the block safe, it does not make the semantics right.

## See also

- Consensus domain-separation activation runbook (`aitbc-ops:docs/ops/consensus-domain-separation-activation-runbook.md`)
  — the #1298 `CONSENSUS_DOMAIN_SEPARATION_HEIGHT` /
  `CONSENSUS_LEGACY_ATTESTATION_UNTIL_HEIGHT` two-height gate; same
  pin discipline, plus the dual-accept window and fleet precondition
  that every validator runs domain-aware code before H.
