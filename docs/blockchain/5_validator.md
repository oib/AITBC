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

**Shape 2 — polluted proofs after a chain-recorded removal (#5322).** Before
the #5322 fix, vote intake in the strict era still counted the accumulated
validator rows while proof verification already counted the strict list — so
a validator removed *on the chain* but still running could vote, its prepare
entered the stored lock proofs, and every correct node then refused those
proofs. Once a proof carrying the removed validator's vote is stored, the
height is wedged for good at consensus level:

- The shape-1 steps above **do not help** (measured 0/10). They only lower
  the round-change quorum — but the failure is in proof *verification*,
  which never reaches the quorum question: a proof carrying a vote of a
  validator the strict list does not count is refused regardless of
  arithmetic.
- Re-enabling the validator does not help either: the chain-recorded
  removal at or below the stuck height's parent is immutable history, and
  the strict derivation reads exactly that history.
- Editing stored vote state does not help in the other direction either —
  the proofs are what correct nodes are locked on; there is no correct
  replacement.

With the #5322 fix deployed this shape can no longer *form*: strict-era
intake counts the same canonical list as verification, so a chain-removed
validator's vote is refused at intake even when it hits the wire well inside
the quorum window — pinned by `test_strict_removal_rotation_5327.py`, where
the round breaks between first and second votes, the removed validator's
prepare is on the wire, and the height still gets its block by rotation.

A height already wedged in shape 2 has no consensus-level recovery; the only
resolution is chain surgery (rolling back to before the stuck height), which
is an operator action outside this runbook. The operational lesson is
prevention-ordering: a chain-recorded removal of a validator whose node keeps
running was the dangerous case exactly because every round it kept voting in
risked storing an unfreezable proof.

### Ordering: version 55 before the first chain removal (#5333)

A chain-recorded removal must never land before state-transition version 55
is active. v55 is the first version that binds the `validator_deactivation`
table into the committed side-table hash; before it, the table is part of
the chain state every node writes but nothing fleet-verifies. Once the
strict vote rule is armed, that table is consensus-*effective* — the strict
derivation reads it regardless of `CONSENSUS_CHAIN_SLASHING_ENABLED`, which
gates only the legacy selection paths — so a marker row that is silently
lost or corrupted on one node (a partial restore, surgery, the rollback
scenarios above) changes the validator set that node counts with no error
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
