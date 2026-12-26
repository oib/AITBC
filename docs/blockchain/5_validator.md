# Validator Operations

**Last Updated:** 2026-09-16

Guide for running a validator node in the network.

> There is no `aitbc-chain validator` binary and no self-serve registration
> command. Validator membership is **operator-controlled** through the node
> configuration, and inspected through `aitbc blockchain consensus`.

## Becoming a Validator

### Requirements

| Requirement | Value |
|-------------|-------|
| Membership | Address listed in `VALIDATOR_SET` on every node |
| Signing key | Address → private-key entry in local `VALIDATOR_KEYS` |
| Node uptime | 24/7 operation expected |
| Software | Same `/opt/aitbc` revision as the rest of the fleet |

### Configuration

Validator set membership is configured, not registered on-chain. On every
node in the fleet (`/etc/aitbc/blockchain.env` or `node.env`):

```bash
MULTI_VALIDATOR_CONSENSUS_ENABLED=true
# JSON list — identical on all nodes
VALIDATOR_SET='[{"address":"0xaaa...","stake":"1000"},
                {"address":"0xbbb...","stake":"1000"}]'
MULTI_VALIDATOR_MIN_ATTESTATIONS=2
```

On the validator node itself, the signing key lives in
`/etc/aitbc/validator-secrets.env` (loaded only by the blockchain units):

```bash
# JSON mapping of validator address -> private key this node controls
VALIDATOR_KEYS='{"0xaaa...":"<private key>"}'
# Single-proposer mode also uses PROPOSER_KEY / keystore/proposer.json
```

Keep `VALIDATOR_KEYS` out of the repository and out of shared env files — it
holds raw private keys. Restart the node to pick up changes:

```bash
systemctl restart aitbc-blockchain-node
journalctl -u aitbc-blockchain-node -f
```

## Validator Duties

### Block Production

Validators take turns producing blocks under `MultiValidatorPoA`:

- Round-robin proposer selection over the active validator set — one slot per
  height and round; the set itself does not rotate on a schedule (#848)
- `block_time_seconds` block interval (default 10s)
- If the scheduled proposer misses its slot, the round derived from the
  parent block's timestamp advances and the next validator takes over
  (`consensus_proposer_round_seconds`, default 60)
- Blocks carry the proposer's signature plus at least
  `multi_validator_min_attestations` (default 2) validator attestations

### Transaction Validation

Attestation is a *structural* vote, not an execution proof (#1325, AD
ruling): attesters verify proposal authorization — block and transaction
signatures, parent-hash linkage, nonce ordering against their own parent
state, and round/lock rules — then vote. They do not re-execute the
block's transactions and do not recompute the state root.

Execution validity is enforced at import instead: every node applies the
block's transactions through the full state transition and compares the
resulting state root against the header's committed root (from
`sync_require_state_root_height` on, an absent root is refused outright).
A block attesters voted on can still be refused at import — that is the
designed boundary, not a fault.

### Network Participation

- Maintain the gossip mesh (`gossip_mesh_peer_urls`, validator-only)
- Attest to proposals within `multi_validator_attestation_timeout_seconds`
- Participate in PBFT phases when `pbft_consensus_enabled` (on on the live fleet, together with the view-change protections)

## Validator Monitoring

```bash
# Consensus mode, epoch, view, active/total validators
aitbc blockchain consensus status --chain-id ait-localnet

# Validator set: address, stake weight, reputation, role, last proposed
aitbc blockchain consensus validators --chain-id ait-localnet

# Detected slashing events (condition, rate, amount, height)
aitbc blockchain consensus slashing-history --chain-id ait-localnet
```

Add `--node-url http://<host>:8202` to query a remote node, or hit the backing
RPC endpoints directly: `GET /rpc/consensus/status`, `/rpc/consensus/validators`,
`/rpc/consensus/slashing-history`.

## Removing a Validator — Height Safety (#5321)

A validator being out interacts with the round-change quorum in a way that can
stop the chain for good if done carelessly. Finishing a vote and changing a
round count the same member list only in the strict-certificate era
(`PBFT_CERTIFICATE_STRICT_HEIGHT` armed and passed). Before that height the
round change counts every validator record a node ever accumulated — including
validators removed from `VALIDATOR_SET` — and a round that breaks off between
the first and the second vote can store lock proofs the next round then
demands more votes of than they hold. The height never gets a block again,
and re-enabling the validator does not free it.

Until `PBFT_CERTIFICATE_STRICT_HEIGHT` is armed and passed, removing a
validator — whether by switching it off, dropping it from `VALIDATOR_SET`, or
a chain-recorded removal — must be treated as a height-risking operation and
this row (#5321) must be named in the change record. The same applies to the
operation of giving `PBFT_CERTIFICATE_STRICT_HEIGHT` a fleet height: that
step itself belongs to this row's mitigation and must reference it.

Once the strict era is in force and this fix deployed, all five questions —
finishing a vote, the stored proof, the check of that proof, the round change
and who may vote — count one list (the configured validators minus chain
removals) and a validator being out no longer splits the arithmetic.

### Freeing a stuck height

Two different shapes can wedge a height, and they do not share a recovery.
The steps below free **only the first** — the audit measured them freeing
0/10 heights stuck in the second shape, so recognizing which shape you are
in comes before any action.

**Shape 1 — quorum arithmetic (#5321).** Lock proofs of fewer votes than the
round change demands. If a height is already stuck this way, the recovery
needs no surgery on stored consensus data:

1. Remove the absent validator from `VALIDATOR_SET` **fleet-uniformly** —
   every validator node, same list.
2. Arm `PBFT_CERTIFICATE_STRICT_HEIGHT` at or **below** the stuck height on
   every node (the strict derivation must apply AT that height).
3. Restart the validators.

The round-change quorum at the stuck height then drops to what the stored
proofs hold, the same proofs verify, and the round completes — pinned by
`test_p4_stuck_height_frees_itself`. Do not attempt to edit or delete stored
vote state instead: the lock proofs are correct historical records, the
mismatch was in the quorum arithmetic, and the quorum is what the recovery
changes.

**Shape 2 — proofs a chain-removed validator voted in (#5322, corrected
#5337).** The shape-1 steps free **0 of 10** of these, and the reason is
different: the failure is not in the quorum arithmetic but in proof
*verification*. A proof carrying a vote of a validator the strict list does
not count is refused before the quorum question is ever reached — so no
change to the arithmetic can free the height. How the pollution gets there,
though, depends on the era — and the recovery depends on it too, so read the
cases apart before acting.

Under the **old rule** (strict off, or the strict height above the height in
question) a chain-removed validator still counts as a voter: its prepares
enter stored lock proofs legitimately, and verification accepts them. That
stays true with the #5322 fix deployed — the fix governs the strict era
only. Under the **strict rule AT the height** the same proof is refused:
the strict list does not count the removed validator, one non-canonical
voter poisons the whole certificate, NEW_VIEW never assembles, and the
height never gets a block. Two ways a height can end up wedged this way:

- **(a) Strict era, pre-fix code.** Heights that started under the strict
  rule on code older than `35b86cb8f`: vote intake there counted the
  accumulated rows even in the strict era, so the removed validator's
  prepares entered the proofs directly. This is the original audit
  measurement. **No reliable way out is known for this case.** It could only
  ever exist where the strict height was armed on pre-fix code — on a fleet
  that arms strict only now, with the fix deployed, it does not exist.
- **(b) The migration moment.** A height in progress or stuck under the old
  rule can hold proofs the removed validator legitimately voted in. If the
  strict height is then set at or below that height, verification turns
  strict AT that height and every such proof becomes unverifiable —
  measured 16 of 16 wedged, *with* the #5322 fix deployed. **The recovery:
  take the strict height back on every node (above the stuck height) and
  restart.** The proofs verify under the old rule again and the height
  completes — measured 8 of 8. Then re-plan the strict height by the rule
  below.

What does not help in either case: the shape-1 steps (they only move the
quorum — 0/10), re-enabling the validator (the chain-recorded removal at or
below the stuck height's parent is immutable history, and the strict
derivation reads exactly that history), and — this correction matters —
**chain surgery**: the stuck height has no block yet, so there is nothing to
roll back, and the stored votes live in `pbft_safety.json`, not in
`chain.db` — removing blocks does not even touch them.

### Arming the strict height — the one ordering rule

`PBFT_CERTIFICATE_STRICT_HEIGHT` must be a height that **has not started
yet** — never a height in progress, and never a height anyone suspects of
being stuck. (The shape-1 recovery above is the deliberate exception: there
no validator was ever removed on the chain, so the proofs hold only votes
the strict list counts, and strict verification accepts them — arming at
the stuck height is safe precisely because shape 2 does not apply.) Heights below it stay non-strict forever: old-rule verification
applies to them permanently, so whatever proofs they hold remain valid.
Heights from it on start strict from their first round, and strict-era vote
intake refuses a chain-removed validator's prepare even when it hits the
wire well inside the quorum window — pollution can no longer form, pinned by
`test_strict_removal_rotation_5327.py` (the round breaks between first and
second votes, the removed validator's prepare is on the wire, and the height
still gets its block by rotation). Arming it at or below an in-progress
height is exactly case (b) above — the one operator action that *creates*
the wedge it was meant to prevent.

### What to do — the decision table

First tell the shapes apart, then act. The telling question needs no log:
**was a validator removed on the chain before this height?** If yes, you are
in shape 2; if no, shape 1. (For those who can read logs: the refusal is
only logged at debug level, `pbft_vc_engine.py`.)

| height stuck or in progress under the old rule, and the validator is | what to do |
|---|---|
| switched off, or dropped from `VALIDATOR_SET` (no chain removal) | the shape-1 three steps above |
| removed on the chain | restart the validators; **leave the strict height alone** — arming it over this height is what wedges it |
| removed on the chain, and the strict height was already set at or below this height | take the strict height back above this height on every node, restart — then re-plan it per the ordering rule |
| only down — nobody removed anything | leave it in `VALIDATOR_SET`, do **not** switch it off, bring it back; do not restart the other validators meanwhile |

The last row is measured (#5327 comment 160730): a validator merely down
comes back and the height proceeds in the first round after, 8 of 8 — while
switching it off in the nodes' own records wedges the height 4 of 4. And do
not restart other validators while one is down: three of four must vote, so
every such restart stops the chain until the missing one is back, and every
stopped round is a round broken off — broken-off rounds plus a removal is
exactly the case that gets stuck.

### Ordering: version 55 before the first chain removal (#5333)

A chain-recorded removal must never land before state-transition version 55
is active. v55 is the first version that binds the `validator_deactivation`
table into the committed side-table hash; before it, the table is part of
the chain state every node writes but nothing fleet-verifies. Once the
strict vote rule is armed, that table is consensus-*effective* — the strict
derivation reads it regardless of `CONSENSUS_CHAIN_SLASHING_ENABLED`, which
gates only the legacy selection paths — so a marker row that is silently
lost or corrupted on one node (a partial restore or other chain
surgery) changes the validator set that node counts with no error
anywhere: a consensus split with no alarm. With v55 active the same loss is
a loud aux-root refusal at the next block.

Nothing in the software enforces this ordering — the removal transaction
applies at any height the authority parameter exists, with no version gate.
The discipline holds because every removal needs a transaction signed by the
deactivation-authority account: do not sign one before v55 is active, and
record the v55 activation height in the same change record as the first
removal. Two consequences worth naming in the runbook:

- The ordering protects any future strict arming, not just an already-armed
  one — sign nothing before v55 regardless of where the strict height sits.
- Once the strict era is in force, a chain removal counts for the vote
  machinery even with `CONSENSUS_CHAIN_SLASHING_ENABLED` off. The flag gates
  only the legacy paths, so "slashing is disabled" never means a removal is
  inert.


## Rewards and Slashing — Not Token Economics

No block-reward or token-slashing economics are wired into block production.
Do not plan operations around proposer rewards, uptime multipliers, or
stake-percentage penalties — none of them move account balances.

What does exist inside the MV-PoA engine:

- **Consensus bookkeeping only.** `SlashingManager` records `SlashingEvent`s
  (double-sign, unavailability, invalid block, slow response) with a *rate*
  applied to the validator's `validator_set` stake weight — an internal score,
  not a wallet balance. `consensus_slashing_enabled` (default true) and
  `consensus_byzantine_threshold` (default 3 strikes before deactivation)
  govern detection and demotion to standby.
- **Attestation gating.** Blocks produced without enough validator
  attestations are rejected during sync — that is the enforcement, not a
  balance deduction.
- **Inspection.** `aitbc blockchain consensus slashing-history` shows detected
  events; `Amount Slashed` reads "not levied" when an event was detected but
  never applied to the consensus record.

## Next

- [Node Quick Start](../getting-started/node-quickstart.md) — Get started
- [Consensus](./4_consensus.md) — Consensus mechanism
- [Monitoring](./7_monitoring.md) — Monitoring
