from __future__ import annotations

import os
import uuid as uuid
from decimal import Decimal as Decimal
from pathlib import Path
from typing import Any as Any

from pydantic import BaseModel as BaseModel, Field as Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from aitbc.constants import DATA_DIR

from .config_bridge import BridgeConfig
from .config_chain import SyncConfig
from .config_consensus import (
    _JOURNAL_DEPENDENT_FLAGS as _JOURNAL_DEPENDENT_FLAGS,
    ConsensusConfig,
    _abandon_gap_findings as _abandon_gap_findings,
    pbft_protection_findings,
    uc_combo_findings,
)
from .config_env import (
    _CHAIN_ENV_FILES,
    _chain_env_raw as _chain_env_raw,
    DEFAULT_ISLAND_ID as DEFAULT_ISLAND_ID,
    KEYSTORE_DIR as KEYSTORE_DIR,
    ProposerConfig as ProposerConfig,
    SHARED_ACTIVATION_HEIGHT,
    UC_TIMING_MARGIN_SECONDS as UC_TIMING_MARGIN_SECONDS,
    V13_HEIGHT_NOT_ARMED as V13_HEIGHT_NOT_ARMED,
)
from .config_infra import InfraConfig
from .config_node import NodeConfig


# AUDIT-KEYCUSTODY-1 (#3140): crown-jewel signing secrets resolve from
# systemd credentials (LoadCredentialEncrypted + systemd-creds decrypt
# fallback) before env/env_file values, so the keys can leave the
# plaintext env files without a code change. A mounted credential wins
# over a stale env copy; unmigrated hosts are unaffected
# (credential_secret returns None and the env value stands).
_CREDENTIAL_SECRET_FIELDS = {
    "PROPOSER_KEY": "proposer_key",
    "VALIDATOR_KEYS": "validator_keys",
    "GENESIS_PRIVATE_KEY": "genesis_private_key",
    "BRIDGE_RELEASE_PRIVATE_KEY": "bridge_release_private_key",
}


class ChainSettings(ConsensusConfig, InfraConfig, BridgeConfig, SyncConfig, NodeConfig, BaseSettings):
    model_config = SettingsConfigDict(
        env_file=_CHAIN_ENV_FILES, env_file_encoding="utf-8", case_sensitive=False, extra="ignore"
    )

    # v0.25.7: historical state-transition rule changes are gated by block version.
    # New blocks set state_transition_version=2 in their metadata. Blocks that
    # lack the version key are treated as v1 if their height is below this value
    # and as v2 at or above it. Default 0 means all unversioned blocks are v1,
    # so new chains with no history work under v2 from the first produced block.
    state_transition_v2_height: int = 0
    # S-4: per-escrow custody (v3) activation height. New blocks at or above this
    # height set state_transition_version=3. Default 0 means v3 is not activated;
    # existing chains continue under v2 until the operator sets a positive height.
    state_transition_v3_height: int = 0
    # GAP-42 remainder: consensus-enforced stake lock windows (v4). At or above
    # this height, STAKE_RELEASE txs must name their lock tx hashes and the
    # locks must have matured. Hardcoded rather than env-dependent because the
    # activation is itself consensus: an env-drifted fleet would fork. The
    # proposer stamps it into block_metadata and followers replay that stamp.
    state_transition_v4_height: int = 11000
    # Fail-closed authority gates (v5). At or above this height,
    # ESCROW_RELEASE/ESCROW_REFUND require a configured settlement authority,
    # GOVERNANCE_EXECUTE requires the governance_executors chain parameter, and
    # BRIDGE_RELEASE/BRIDGE_REFUND must carry the bridge pseudo-sender. Below it
    # CANONICAL-HOME INVARIANT (#5131): every env-gated rung height below is
    # pinned in exactly one file per host — the canonical blockchain env file
    # (``/etc/aitbc/blockchain.env``). Never pin STATE_TRANSITION_V*_HEIGHT in
    # a service-specific env file: the pydantic resolution path and most
    # systemd units read only the canonical file, so a scattered pin is
    # invisible to resync tools and the RPC, and they resolve post-rung
    # heights under pre-rung rules (AUDIT-BN-V35-PIN-NODE-ONLY-1 — v35 sat
    # only in aitbc-blockchain-node.env). ChainSettings scans sibling env
    # files at startup and warns loudly on absence or divergence; keep the
    # tree silent.
    #
    # the same checks stay lenient so sealed history replays. Hardcoded like
    # v4 — the activation is itself consensus — so keep it ahead of the chain
    # head until every fleet node runs a build that knows the rules.
    state_transition_v5_height: int = 24000
    # v6: a BRIDGE_REFUND must name the sealed BRIDGE_LOCK it repays on the same
    # chain (payload.lock_tx_hash, sender/amount match, not already refunded).
    # Below it refunds stay lenient for replay. Unlike v5 this is env-gated
    # (STATE_TRANSITION_V6_HEIGHT) rather than baked — set it uniformly on
    # every node once the fleet runs a build that enforces it; fleet-config-check
    # watches for drift. 0 disables the gate.
    state_transition_v6_height: int = 0
    # v7: a GPU_REGISTER for an existing gpu_id must come from the registrant
    # recorded on that row (registered_by = the first registrant's tx sender).
    # Below it any funded account could overwrite another provider's GPU
    # registration; replay keeps that lenient behavior. Activated fleet-wide
    # at block 24650 on 2026-09-26 and verified across a full proposer
    # rotation, so the height is now consensus and is hardcoded like v4/v5 —
    # a lost env file must not re-open the overwrite rule.
    state_transition_v7_height: int = 24650
    # v8: stamped-version integrity. At or above this height a block's
    # recorded block_metadata.state_transition_version becomes advisory —
    # validation always uses the height-derived version, and a mismatched or
    # missing stamp is logged + counted (block_version_stamp_mismatch_total)
    # rather than obeyed or rejected. block_metadata is covered by neither
    # the block hash nor the proposer signature, so trusting the stamp would
    # let any relay pick the rules a block is validated under. Below this
    # height the stamp stays proposer-controlled and trusted (pre-v8
    # semantics); the fleet audit showed every recorded stamp matches its
    # height-derived version, so no historical block is affected. Activated
    # fleet-wide at block 24800 on 2026-09-26 and proven over a full
    # rotation plus node0's range-sync import, so the height is now
    # consensus and hardcoded like v4/v5/v7 — a lost env file must not
    # silently return a node to trusting the recorded stamp.
    state_transition_v8_height: int = 24800
    # v9: transaction authorization. At or above this height every
    # user-originated transaction must carry a valid sender signature at
    # apply time (V9_UNSIGNED_ALLOWED_TX_TYPES in state/v9_policy.py are
    # the only unsigned exceptions, each with its own authority check),
    # served block transactions carry the stored signed envelope, and
    # attesters verify tx signatures + nonce order against their own
    # parent state before signing. None means v9 is NOT activated: the
    # same rules still evaluate in shadow mode — every would-reject logs
    # and counts v9_would_reject_*_total instead of rejecting, so the
    # allowlist can be proven complete against live traffic. Activated
    # fleet-wide at block 30400 on 2026-09-30 after a >24h clean shadow
    # window and a nine-type canary sweep with zero substantive
    # v9_would_reject counters, so the height is now consensus and is
    # hardcoded like v4/v5/v7/v8.
    state_transition_v9_height: int | None = 30400
    # v10: GPU_DEREGISTER. At or above this height the registrant of a gpu_registration row can set it to
    # ``deactivated`` with a signed GPU_DEREGISTER; GPU_ALLOCATE against a deactivated row is refused. Below
    # it the type name has no consensus meaning at all and a block carrying it replays exactly as before (a
    # plain value transfer), so sealed history is untouched; None still disables it the same way. Every
    # validator and follower must run a build that knows the type BEFORE this height: an older build leaves
    # the row ``active`` and would accept a later GPU_ALLOCATE the new rules refuse. Activated fleet-wide
    # at block 32100 on 2026-10-02, proven over a full proposer rotation and the first live GPU_REGISTER /
    # GPU_DEREGISTER sealed under it (blocks 32803/32804), so the height is now consensus and is hardcoded
    # like v4 to v9. An environment value (STATE_TRANSITION_V10_HEIGHT) still overrides this default.
    # fleet-config-check watches for drift.
    state_transition_v10_height: int | None = 32100
    # v11: ESCROW_FEE_SWEEP. At or above this height the settlement authority may sweep a settled escrow's
    # custody residue — the withheld platform fee plus rounding dust that v3 custody strands in the
    # per-escrow account — to the recipient pinned by the on-chain ``escrow_fee_recipient`` chain parameter
    # (env fallback ESCROW_FEE_RECIPIENT, unset fails closed). Apply-time rules: payload.job_id names the
    # custody account, sender must equal ``escrow_settlement_authority`` resolved at apply height, recipient
    # must equal the resolved fee recipient, and value is bounded only by the custody balance — the same
    # trust bound the authority already holds over each release's amount. Below this height the type name
    # has no consensus meaning at all and a block carrying it replays exactly as before (a plain value
    # transfer), so sealed history is untouched; None still disables it the same way. Every validator and
    # follower must run a build that knows the type BEFORE this height: an older build would apply a sealed
    # sweep as a plain transfer and diverge. Activated fleet-wide at block 35400 on 2026-10-05 — all five
    # hosts agreed on the transition block's hash and production continued cleanly past it — so the height
    # is now consensus and is hardcoded like v4 to v10. An environment value (STATE_TRANSITION_V11_HEIGHT)
    # still overrides this default. fleet-config-check watches for drift.
    state_transition_v11_height: int | None = 35400
    # v12: authority-parameter value checks. At or above this height a GOVERNANCE_EXECUTE ``parameter_change``
    # to one of the five authority chain parameters (governance_executors, bond_slash_authority,
    # bridge_release_authority, escrow_settlement_authority, escrow_fee_recipient) must carry a well-formed
    # value: non-empty, every comma-separated element a canonical 0x+40-hex address, no zero address, no
    # duplicates after canonicalisation, at most one element for the four single-address parameters, and —
    # for governance_executors — at least one member holding the baked executor minimum (DEFAULT_TX_FEE_UNITS,
    # the lowest balance that can pay a fee; decided as a constant, not the tx's fee, because consensus has no
    # minimum fee). Below the height a malformed value seals exactly as before (B9: a typo'd, empty or
    # never-funded executor list seals and freezes all parameters), so sealed history is untouched; None still
    # disables it the same way. Every validator and follower must run a build that enforces the checks BEFORE
    # this height: an older build would seal a transaction the fleet rejects and diverge. Activated fleet-wide
    # at block 37500 — STATE_TRANSITION_V12_HEIGHT=37500 was set on all five hosts and block 37500 stamped
    # version 12 — so the height is now consensus and is hardcoded like v4 to v11. An environment value
    # (STATE_TRANSITION_V12_HEIGHT) still overrides this default. fleet-config-check watches for drift.
    state_transition_v12_height: int | None = 37500
    # v13 (V-2): GOVERNANCE_EXECUTE applies the sealed GOVERNANCE_PROPOSE's
    # stored execution_payload; an execute naming no earlier-sealed proposal —
    # or carrying a payload that differs from it — is refused in admission and
    # block verification, and a GOVERNANCE_PROPOSE must carry the
    # execution_payload it commits to. Default: SHARED_ACTIVATION_HEIGHT (the
    # shared ACT-1 activation). STATE_TRANSITION_V13_HEIGHT overrides it;
    # V13_HEIGHT_NOT_ARMED parks the rules as dead code.
    state_transition_v13_height: int | None = SHARED_ACTIVATION_HEIGHT
    # v14 (V-3 + V-4, same shared ACT-1 height): block headers carry
    # aux_state_root — the fingerprint over the 13 committed side tables
    # after the block's transactions apply — bound into the block hash and
    # verified at import; and a BRIDGE_LOCK carrying no derivable leaf data
    # is refused in apply instead of only counted by the dry-run guard.
    # STATE_TRANSITION_V14_HEIGHT overrides it; V13_HEIGHT_NOT_ARMED parks
    # the rules as dead code. Both thresholds move together: the STOP-rule
    # "move H" path sets both on every host.
    state_transition_v14_height: int | None = SHARED_ACTIVATION_HEIGHT
    # v15 (EDGE-REG-CONSENSUS-1, operator card 21 Oct): ``edge_node_registration``
    # leaves the committed side-table set — ``committed_fingerprint`` covers 12
    # tables at/after this height instead of 13. The v14 set stays frozen for
    # replay of already-sealed eras. ``None`` (the default) keeps the rule
    # unarmed: the activation height is a separate operator pin, set on every
    # host together with the validator restart wave — a mid-rollout mixed set
    # would reject blocks as aux_state_root mismatches.
    state_transition_v15_height: int | None = None
    # v16 (GPU-ADMISSION-1 #384, operator ruling 24 Oct — multisig-accounts moves
    # to v17 if it lands second): GPU_ALLOCATE must name ``allocation_id`` and an
    # existing ``gpu_id`` at validation, not only at apply. ``None`` (the
    # default) keeps the rule unarmed: the activation height is a separate
    # operator pin, set on every host together with the validator restart wave.
    state_transition_v16_height: int | None = None
    # v17 (BNT-1 revival, operator ruling 28 Oct — multisig-accounts moves to
    # v18): the v9 signature rule additionally admits ``STAKE_LOCK``,
    # ``STAKE_RELEASE``, ``BOUNTY_LOCK``, ``BOUNTY_PAYOUT`` and
    # ``BOUNTY_REFUND`` carrying a well-formed ``payload.auth`` in place of a
    # top-level sender signature — the keyless protocol escrow cannot sign and
    # the auth is re-verified for binding immediately after (option 1 of
    # docs/design/v9-unsigned-protocol-transfers.md). HTLC_* and unsigned
    # AUTO_STAKE stay dead (they emit no auth). The height is code-pinned at
    # 8900 — the bc-2 activation (fleet wave 28 Oct, operator card 4A): a
    # permanent historical gate belongs in code like the v4-v14 literals,
    # not in driftable env pins. ``None`` keeps the rule unarmed for a chain
    # that wants it deferred; per-chain env still overrides the literal.
    state_transition_v17_height: int | None = 8900
    # v18 (deterministic committed apply — remediates
    # docs/design/v14-aux-root-nondeterminism.md): at/after this height the
    # apply output is a pure function of (transaction, prior state, block
    # header) — ``stake`` leaves the committed side-table set, liquidity
    # stake ids derive from ``tx_hash`` (``liq_<tx_hash[:16]>``) instead of
    # ``secrets.token_hex``, and every ``datetime.now(UTC)`` on the apply
    # path (locked_until, accrual elapsed, bond verdict) is replaced by the
    # sealed header timestamp. ``None`` (the default) keeps the rule
    # unarmed: the activation height is a separate operator pin, set on
    # every host together with the validator restart wave — a mid-rollout
    # mixed set would reject blocks as aux_state_root mismatches.
    state_transition_v18_height: int | None = (
        9600  # armed 9600 fleet-wide 2026-10-28 (env pin -> literal per the v17 pattern); None keeps the rule unarmed for future configs; per-chain env still overrides
    )
    # v19 (BOND-LOCK-TOPUP-SLASHED-1, #782): at/after this height validate and
    # admission refuse a ``BOND_LOCK`` top-up whose existing bond row is not
    # ``status=active`` — topping up a slashed/released bond used to raise
    # ``amount`` while the row kept its terminal status, stranding the funds
    # (release and slash both require ``active``). ``None`` (the default) keeps
    # the rule unarmed: the activation height is a separate operator pin, set
    # on every host together with the validator restart wave.
    state_transition_v19_height: int | None = None
    state_transition_v20_height: int | None = None
    # v21 (AGENT-SPEND-B-1, #1142): on-chain agent spend sessions. At/after
    # this height ``AGENT_SESSION_GRANT``/``AGENT_SESSION_REVOKE`` manage the
    # ``agent_spend_session`` table, session-bound senders must name a live
    # ``payload.session_id`` on TRANSFER/ESCROW_LOCK, and spends accrue to the
    # ``agent_spend_ledger`` day bucket (height // 1290) inside the same apply
    # transaction. Both tables join the committed fingerprint set at v21.
    # ``None`` (the default) keeps the rule unarmed: the activation height is
    # a separate operator pin, set on every host together with the validator
    # restart wave — a mid-rollout mixed set would apply different session
    # rules and fork.
    state_transition_v21_height: int | None = None
    # v22 (BOND-RELEASE-001, BOND-LOCK-TOPUP-PROVIDER-MISMATCH, #1166/#1167):
    # bond ownership bound to the persisted provider (mandatory
    # payload.provider == signer == bond.provider), the absolute lock
    # ceiling ``min(now + lock_days, created_at + 3650d)`` with
    # post-ceiling top-ups refused, and NULL locked_until failing closed
    # on release. The 3650-day horizon is a compile-time protocol
    # constant (PROTOCOL_MAX_LOCK_DURATION) — never env/config-driven.
    # ``None`` (the default) keeps the rule unarmed: the activation
    # height is a separate operator pin, set on every host together with
    # the validator restart wave.
    state_transition_v22_height: int | None = None
    # v23 (R12-05-F1/#1232 + R14-06-F1/#1230): escrow obligation bound.
    # ESCROW_RELEASE/ESCROW_REFUND value is capped by the job's remaining
    # obligation (Σ ESCROW_LOCK.value − Σ prior release/refund.value,
    # tx-derived); ESCROW_FEE_SWEEP is capped by custody − remaining
    # obligation (residue only). Locks/settlements with unparseable value
    # fail closed as unbounded obligation. ``None`` keeps the rule
    # unarmed: activation height is an operator pin set fleet-wide with
    # the restart wave — a mid-rollout mixed set would apply different
    # settlement rules and fork.
    state_transition_v23_height: int | None = None
    # v24 (#1314 R1/R2): stale-state and proposer/importer parity fixes —
    # central identity-map invalidation after raw-SQL writes, authoritative
    # reads at the V-site inventory, and Transaction-row visibility parity
    # between proposer and importer. ``None`` (the default) keeps every
    # rule unarmed: the activation height is an operator pin set fleet-wide
    # with the restart wave — a mid-rollout mixed set would apply different
    # state rules and fork. Second independent boundary per AD ruling: the
    # existing v23 ruleset stays untouched; v24 activates only the #1314
    # changes on top of it.
    state_transition_v24_height: int | None = None
    # v25 (#1566): GPU_REGISTER price_per_hour bounds — the payload price must
    # be a finite Decimal in [0, Numeric(20,8) max] at validate AND apply.
    # ``None`` (the default) keeps every rule unarmed: the activation height is
    # an operator pin set fleet-wide with the restart wave — a mid-rollout
    # mixed set would apply different state rules and fork, and an unguarded
    # bound would diverge replay of any historical block carrying an
    # out-of-range price.
    state_transition_v25_height: int | None = None
    # v26 (#2186 DEV3-BLOCK-SCOPED-RUNG-1): at or above this height the
    # pre-registered bridge mutations (BRIDGE_LOCK debit, BRIDGE_RELEASE /
    # BRIDGE_REFUND credit) are deferred to block apply *unconditionally* —
    # the rule becomes a property of the block version instead of the
    # process-local ``block_scoped_preregistered_transactions`` setting.
    # ``None`` (the default) leaves the setting in charge at every height, so
    # this is byte-identical to pre-rung behaviour (the fleet runs the setting
    # true and construction refuses env-false). Activation is a separate
    # operator pin set fleet-wide with a restart wave.
    state_transition_v26_height: int | None = None
    # v27 (#2252 BRIDGE-SIG-NONCE-OVERRIDE-1): at or above this height a tx
    # carrying a ``bridge_signature`` (BRIDGE_LOCK) keeps its signed envelope
    # nonce at apply instead of having it rewritten to the account's live
    # nonce — the authority signature binds that nonce, so the rewrite made a
    # second lock sharing a nonce (block-scoped preregistration) fail
    # verification after the first sealed. ``None`` (the default) keeps the
    # rewrite at every height: byte-identical to pre-rung behaviour and to
    # historical replay. Activation is a separate operator pin set fleet-wide
    # only after every validator runs the code — a mixed set would apply
    # different rules and fork.
    state_transition_v27_height: int | None = None
    # v28 (#2403 GPU-DEALLOCATE-1): at or above this height ``GPU_DEALLOCATE``
    # is a consensus tx type — a signed, value-zero transaction that marks an
    # existing ``gpu_allocation`` row ``completed``. Until now nothing could
    # transition an allocation out of ``active``, so ``active_allocations``
    # counted open rows forever and deregister left the GPU permanently
    # spoken-for. The tx is admitted only at/above this height: below it the
    # name has no consensus meaning and the tx is refused at the door and at
    # validation rather than sealed as a plain transfer. ``None`` (the
    # default) keeps the rule unarmed: the activation height is an operator
    # pin set fleet-wide with the validator restart wave — a mid-rollout
    # mixed set would apply different rules and fork.
    state_transition_v28_height: int | None = None
    # v29 (#2480 OPERATOR-AUTH-REPLAY-1): at or above this height an
    # operator-shaped ``payload.auth`` (signed message with no account
    # ``nonce``) on a gossip-admissible protocol type must carry the
    # one-shot ``auth_nonce`` and its ``auth.signature`` may be applied at
    # most once — checked against same-block applications and every sealed
    # transaction. Below the height the rules are unchanged so historical
    # blocks and in-flight legacy auths replay identically. ``None`` (the
    # default) keeps the rung dormant: pin fleet-wide only after every
    # validator runs the code, since a mixed set would apply different
    # rules and fork.
    state_transition_v29_height: int | None = None
    # v30 (#2484 BOUNTY-PAYOUT-INVARIANTS-1): at or above this height a
    # ``BOUNTY_PAYOUT``/``BOUNTY_REFUND`` may not push a bounty's total
    # outflow past its summed ``BOUNTY_LOCK`` value, and a ``BOUNTY_PAYOUT``
    # may pay a given ``submission_id`` at most once — computed from sealed
    # ``Transaction`` rows plus same-block accumulators, never the
    # RPC-mutated ``BountyContract`` row. Below the height the rules are
    # unchanged so historical blocks (incl. the v17 payout+refund pair)
    # replay identically. ``None`` (the default) keeps the rung dormant:
    # pin fleet-wide only after every validator runs the code, since a
    # mixed set would apply different rules and fork.
    state_transition_v30_height: int | None = None
    # v31 (#2789 AUDIT-CHAIN-TX-NAN-VALUE-1): at or above this height a
    # transaction's ``value``, ``fee`` — and ``amount`` when present — must
    # be JSON integers (``bool`` excluded). NaN survives every ``<0`` /
    # ``>MAX`` / balance comparison (all False), then ``balance ± NaN``
    # binds NULL through sqlite3 and silently NULLs account balances;
    # ``Infinity`` escapes ``int()`` as OverflowError inside validation.
    # Below the height the rules are unchanged so historical blocks replay
    # identically. ``None`` (the default) keeps the rung dormant: pin
    # fleet-wide only after every validator runs the code, since a mixed
    # set would apply different rules and fork.
    state_transition_v31_height: int | None = None
    # v32 (#3069 AUDIT-CONSENSUS-NEGATIVE-AMOUNT-1): at or above this height a
    # transaction's ``value`` and ``fee`` must be non-negative. Validation
    # previously carried no sign check — ``sender_balance < value + fee``
    # trivially passes for negative amounts — while ``apply_transaction``
    # raises, producing a validate-pass/apply-raise divergence: a block
    # carrying such a tx is unimportable by construction. Not exploitable
    # today (mempool intake normalizes first), so this is defense-in-depth
    # closing the last validate/apply asymmetry class. Below the height the
    # rules are unchanged so historical blocks replay identically. ``None``
    # (the default) keeps the rung dormant: pin fleet-wide only after every
    # validator runs the code, since a mixed set would apply different rules
    # and fork.
    state_transition_v32_height: int | None = None
    # v33 (#3983 GPU-ONCHAIN-DEACTIVATED-STILL-ALLOCATED-1): at or above
    # this height ``GPU_DEREGISTER`` is invalid while the target GPU still
    # has an ``active`` allocation row. The v10 rule intentionally left
    # allocations untouched because no transaction could close them; v28
    # added that close path, so once armed the registrant must release the
    # allocation first instead of leaving a deactivated GPU permanently
    # spoken-for. Below the height the rules are unchanged so historical
    # blocks replay identically. ``None`` (the default) keeps the rung
    # dormant: pin fleet-wide only after every validator runs the code,
    # since a mixed set would apply different rules and fork.
    state_transition_v33_height: int | None = None
    # v34 (DEFECT-NONCE-GAP-DEADLOCK-1 arm A, #4967, operator ruling A+D):
    # at or above this height a nonce-AHEAD apply refusal is deferred only
    # for ``mempool_nonce_gap_deferral_ttl_seconds`` since its first observed
    # deferral; past the bound the refusal goes terminal as
    # ``nonce_gap_unfilled`` — the tx is evicted, its ``rejected`` identity
    # rides the block's ``rejected_txs`` metadata to followers, and the dead
    # (sender, nonce) gap stops squatting the pool forever (#4810's deferral
    # stays correct below the bound — a temporary gap still fills). The bound
    # state is proposer-local wall-clock, never committed; the version pin
    # exists so the behaviour change rolls out as a deliberate fleet-wide
    # activation rather than silently on deploy. ``None`` (the default)
    # keeps every deferral unbounded: byte-identical to pre-rung behaviour.
    # Pin fleet-wide only after every validator runs the code.
    state_transition_v34_height: int | None = None
    # v37 (AUDIT-IPFS-SUB-UNBOUNDED-FIELDS-1, #5039): at or above this height
    # IPFS_SUBSCRIPTION payload fields are bounded in validation — both the
    # sequential validator and the pure-path validation delta. Today
    # ``duration_blocks``/``quota_bytes`` need only be positive/non-negative
    # ints and ``island_id`` only truthy, so a 2**63 duration or quota passes
    # validation and raises OverflowError at flush, a list island_id raises
    # sqlite3.ProgrammingError, and the proposer aborts the whole block
    # proposal for it — with nothing limiting how often, since the sender is
    # never charged and the eviction never propagates. Bounds are
    # overflow-safety bounds, not policy: duration caps at ten years of
    # blocks, per-transaction quota at 1 PiB, accumulated row quota below
    # the int64 ceiling, island_id a strict string of at most 128 chars.
    # v35/v36 are allocated to sibling audit rows in flight; the cascade
    # skips unset numbers, so the gap is mechanically harmless regardless
    # of landing order. ``None`` (the default) keeps the rung dormant:
    # byte-identical pre-rung rules. Pin fleet-wide only after every
    # validator runs the code.
    state_transition_v37_height: int | None = None
    # v35 (#5032, AUDIT-BN-LIQUIDITY-APY-REPAID-EVERY-CLAIM-1): at or above this
    # height ``_realize_fixed_apy`` realizes only the delta between the lifetime
    # fixed-APY owed and the stake's ``fixed_rewards_realized`` watermark, so
    # repeated LIQUIDITY_CLAIMs no longer re-pay the whole lifetime accrual and
    # emission shortfalls pay partially with the remainder staying accrued.
    # Below the height the legacy full-lifetime realization replays
    # byte-identically. Stakes active at activation carry a zero watermark, so
    # their first post-rung realization pays the full lifetime once before
    # delta accrual starts — bounded and deliberate (see #5032 evidence).
    # ``None`` (the default) keeps the rung dormant: pin fleet-wide only after
    # every validator runs the code, since a mixed set would fork.
    state_transition_v35_height: int | None = None

    # v36 (#5031, AUDIT-BN-PROTOCOL-AUTH-FEE-UNBOUND-1): at or above this height
    # unsigned protocol transfers (STAKE_LOCK/STAKE_RELEASE/STAKE_UNBOND/
    # BOUNTY_LOCK/BOUNTY_PAYOUT/BOUNTY_REFUND authorised by ``payload.auth``)
    # must carry ``fee == 0`` — the envelope fee is outside the signed auth
    # while apply debits ``value + fee``, so a crafted release could burn the
    # shared escrow — and a STAKE_RELEASE value must equal the exact sum of
    # its named locks, so a dust release can no longer burn a large lock as
    # spent and strand the remaining principal. Below the height both legacy
    # rules replay byte-identically (no sealed row on the live chain violates
    # either). ``None`` (the default) keeps the rung dormant: pin fleet-wide
    # only after every validator runs the code, since a mixed set would fork.
    # (v35 is #5032's liquidity rung, landing in the same batch.)
    state_transition_v36_height: int | None = None
    # #5048 (AUDIT-BN-LOCK-RECIPIENT-UNCHECKED-1, v38 rung): at or above this
    # height a STAKE_LOCK/BOUNTY_LOCK must pay its protocol escrow, and only
    # escrow-paying locks count as locked principal (release lock loading and
    # the v30 bounty outflow bound). Pre-rung replay is byte-identical —
    # golden synthetic history contains non-escrow locks whose releases must
    # keep applying (open islands may carry such history even though bc-2
    # does not). ``None`` keeps the rung dormant until pinned fleet-wide.
    # (v35 is #5032's, v36 #5031's, v37 #5033's — same batch, independent
    # heights.)
    state_transition_v38_height: int | None = None
    # v39 (#5033, AUDIT-BN-LIQUIDITY-APY-SPREAD-OVER-POOL-1): at or above this
    # height a stake's fixed-APY realization accrues to the stake itself
    # (``fixed_rewards_pending``) instead of diluting into the pool-wide
    # ``reward_per_share`` — a large late depositor can no longer harvest
    # another staker's earned yield. ``reward_per_share`` keeps carrying
    # shared fee income only. Realizations already inside the share pool at
    # activation stay there and pay out through the share mechanism — no
    # migration, nothing stranded. Below the height the pool-split replays
    # byte-identically. ``None`` (the default) keeps the rung dormant: pin
    # fleet-wide only after every validator runs the code. (Renumbered from
    # the v37 allocation that collided with #5039; v38 landed as #5048's —
    # same batch, independent heights.)
    state_transition_v39_height: int | None = None
    # v40 (#5072, AUDIT-BN-PROTOCOL-ESCROW-LEGS-CONSENSUS-1): at or above this
    # height consensus validation binds the canonical custody legs of the six
    # unsigned payload-auth protocol types — STAKE_RELEASE/STAKE_UNBOND must
    # debit the stake escrow (the unbond marker both legs), BOUNTY_PAYOUT/
    # BOUNTY_REFUND must debit the bounty escrow, and neither a lock's sender
    # nor an outflow's payee may itself be keyless protocol custody. Without
    # it a rogue proposer bypassing admission crafts envelopes that debit any
    # victim (release/unbond wrong-sender theft) or launder shared escrow
    # through the bounty system (escrow-sender lock + payout — the v30
    # outflow bound counts value, never custody). Replay-safe forward-only:
    # bc-2 recon 2026-12-22 — all sealed rows of the six types carry
    # canonical legs, zero escrow-sender locks; open islands may differ,
    # which the dormant default exists for. ``None`` keeps the rung dormant:
    # pin fleet-wide only after every validator runs the code.
    state_transition_v40_height: int | None = None
    # v41 — a bundled rung carrying two independent consensus refusals;
    # pinning the height activates BOTH, disclosed deliberately:
    #
    # 1. (#5040, AUDIT-IPFS-SUB-ZERO-QUOTA-1) consensus validation refuses
    #    IPFS_SUBSCRIPTION envelopes with quota_bytes == 0. Pre-rung a
    #    zero-quota purchase validates and is charged (value > 0 is
    #    enforced) yet the subscription can never serve a single byte — a
    #    strictly useless purchase the chain should never accept.
    # 2. (#5074, AUDIT-BN-RELEASE-DEDUP-1) consensus validation refuses a
    #    BRIDGE_RELEASE for a transfer_id that already has a sealed
    #    confirmed credit on this chain — defence in depth behind the #4430
    #    creation-path fix (clockless deterministic hash + service-level
    #    dedup). Without it two confirms racing a second boundary under the
    #    old clock-salted hash credit the recipient twice, which happened
    #    live: bc-2-island-1 h27007/h27009, transfer a5a7dd9f…, 1.0 AIT
    #    excess. Rejected rows never count (no value moved; the retry path
    #    flips them back when they seal), the row under validation excludes
    #    itself so a sealed credit re-validates for replay, and unsealed
    #    pre-registered rows do not count — the first credit to seal wins,
    #    the loser is refused wherever it then appears.
    #
    # Replay-safe forward-only for both: pre-rung history replays under the
    # old rules byte-identically, and the live duplicate pair sits far below
    # any activation height. ``None`` (the default) keeps the rung dormant:
    # pin fleet-wide only after every validator runs the code.
    state_transition_v41_height: int | None = None
    # v42 (#5118, AUDIT-BN-REPROPOSE-REPLACES-PAYLOAD-1): consensus validation
    # refuses a GOVERNANCE_PROPOSE for a proposal_id when any sealed PROPOSE
    # row for the same id on this chain carries a different sender — the
    # execution binding resolves the newest sealed propose, so pre-rung any
    # account can re-propose an existing id and replace the payload executors
    # end up signing, up to and including one that rewrites
    # ``governance_executors`` to the stranger. The deliberate same-sender
    # amendment path is untouched: only WHO may extend a proposal's propose
    # chain is gated, never WHETHER. The comparison is sender-set based —
    # order-invariant, self-inclusion-immune, and indifferent to same-block
    # successor visibility — so replay can never diverge from first apply:
    # any row whose presence could flip a verdict is one the gate itself made
    # impossible to seal. Admission refuses exactly what apply refuses (the
    # parity pattern), so a stranger re-proposal never enters the pool.
    # Replay-safe forward-only: pre-rung history replays under the old rules
    # byte-identically. ``None`` (the default) keeps the rung dormant: pin
    # fleet-wide only after every validator runs the code.
    state_transition_v42_height: int | None = None
    # v43 (#5133, AUDIT-BN-FORFEIT-FLAG-TRUTHY-1): at or above this height the
    # liquidity-withdraw consent ``payload.forfeit_fixed_apy`` counts only when
    # it is exactly the boolean ``true`` — pre-rung truthiness counted the
    # string "false" (and "0", 1, "true") as consent, so a type-confused or
    # social-engineered signature forfeited the staker's remaining fixed APY
    # against the reader's intent. The failure direction post-rung is safe:
    # a type-confused client sees its withdraw refused, never its consent
    # invented. Rung-gated rather than strict-in-v35 because the strictness
    # changes consensus verdicts — a validator deploying after activation
    # would fork on replay of any interim truthy-string withdraw, while the
    # dormant rung makes deployment timing irrelevant to safety. Pre-rung
    # replay byte-identical. ``None`` (the default) keeps the rung dormant.
    state_transition_v43_height: int | None = None
    # v48 (#5252, AUDIT-GOV-REFUSED-EXECUTE-SHOWN-EXECUTED-1): at or above this
    # height the GOVERNANCE_EXECUTE duplicate refusal counts only executions
    # that actually *applied*, instead of any sealed EXECUTE transaction.
    # Pre-rung the first sealed EXECUTE poisons its proposal forever: the
    # handler declines silently while the transaction seals (payload edge,
    # the proposal not yet sealed in an earlier block), and every resend then
    # declines as "already executed" against that first row — the approved
    # change can never take effect although every surface reports it did.
    # Applied-truth is reconstructed from canonical rows alone (every decline
    # condition is deterministic at the execute's own height), so the
    # evaluation is identical on every node. Pre-rung replay byte-identical.
    # ``None`` (the default) keeps the rung dormant — the fleet pin is the
    # operator's act once every validator runs the code.
    state_transition_v48_height: int | None = None
    # v49 (#5249, AUDIT-BN-SESSION-LIMIT-BYPASS-1): same-owner session
    # activation. At/after this height ``AGENT_SESSION_ACCEPT`` activates the
    # session only when every currently-active session of the same agent
    # belongs to the same owner — the decider being the oldest active session
    # (created height, then session id for canonical tie-break). Pre-rung the
    # spender named which session counted and only that one's limit applied,
    # so a stolen agent key could accept a stranger's (or its own) unlimited
    # session next to the owner's and walk past the cap entirely. The check
    # sits at the accept, not the grant: a grant nobody accepts is inert, and
    # only the accept-time evaluation catches the grant-that-waits ordering
    # (operator ruling, 24 Dec). ``None`` (the default) keeps the rung
    # dormant — the fleet pin is the operator's act once every validator
    # runs the code, exactly like the rungs above.
    state_transition_v49_height: int | None = None

    # v50 (#5250, AUDIT-IPFS-SUB-SMALL-THEN-BIG-1): at or above this height an
    # IPFS subscription renewal that books MORE storage shrinks the remaining
    # time to what the money already paid buys at the bigger size — measured in
    # the price step (whole GiB, rounded up, at least 1) — before the newly
    # paid duration is added: ``remaining = remaining * old GiB // new GiB``.
    # Without it a long cheap small booking followed by a one-block big
    # renewal carries the big quota across the whole cheap window (1 PiB for
    # five million blocks at 63 AIT in the audit's reproduction). Equality
    # stays pure v47 stacking; less storage stays v47 untouched (the member
    # loses, nobody gains). v49 belongs to #5249's session rule; the rungs
    # activate independently by height. Pre-rung replay byte-identical.
    # ``None`` (the default) keeps the rung dormant — the fleet pin is the
    # operator's act once every validator runs the code.
    state_transition_v50_height: int | None = None
    # v46 (#5167/#5169): agent-session consent-binding. At/after this height
    # ``AGENT_SESSION_GRANT`` writes a *pending* session that only binds once
    # the named agent signs the new zero-value lifecycle type
    # ``AGENT_SESSION_ACCEPT`` (activation rows land in the
    # ``agent_spend_activation`` table, which joins the committed fingerprint
    # set at this version); ``AGENT_SESSION_REVOKE`` becomes owner-only (the
    # stolen-key cap-lift dies with the squatting vector the agent-revoke
    # existed to mitigate); grants naming the consensus-known keyless escrow
    # addresses (stake/bounty/HTLC/bond) are refused outright; and expiry
    # ends the binding itself, not just the spend usability. Sessions created
    # below the activation height are grandfathered active without consent.
    # ``None`` (the default) keeps the rule unarmed: the activation height is
    # a separate operator pin, set on every host together with the validator
    # restart wave — a mid-rollout mixed set would apply different consent
    # rules and fork.
    # v51 (#5289, AUDIT-BN-PAYLOAD-TYPE-PAYS-TWICE-1): at or above this height
    # sealed transaction rows store the RESOLVED type — the payload type when
    # the envelope says TRANSFER — instead of the envelope's outer type. The
    # only-once rules (lock already released, bounty in/out totals, proposal
    # already executed) filter confirmed history by the stored type, so a
    # payload-typed release sealed as TRANSFER is invisible to them and the
    # same lock pays out as often as the sender resubmits — with other
    # people's stakes in the escrow. Pre-rung rows keep the envelope type
    # exactly as sealed history carries them (replay byte-identical; the live
    # chain verifiably carries zero rows where the two resolutions differ, so
    # no pre-rung validation outcome depends on the miss); post-rung the row
    # records what the transaction consensus-wise WAS. Releases sealed
    # pre-rung under the envelope type stay invisible to the lookups — the
    # standard consensus-migration shape, accepted deliberately. ``None``
    # (the default) keeps the rule unarmed: the activation height is an
    # operator pin set on every host together with the validator restart
    # wave — a mid-rollout mixed set would store different types and fork.
    state_transition_v51_height: int | None = None
    # v52 (#5293, AUDIT-BN-MISSING-HEADER-FIELD-SKIPS-CHECK-1): at or above
    # this height the import refuses a block whose header timestamp is
    # missing or unparseable, or whose account/side-table roots are absent.
    # Pre-rung an unreadable time silently became datetime.now — a different
    # value on every importing node, and useless besides, since the block
    # hash covers the original time text and no re-served copy can ever
    # verify — and a missing root skipped its comparison entirely (the
    # account-root protection additionally depended on a setting that
    # manual sync_cli resyncs never load). The hash covers the time text,
    # so refusal is the only coherent verdict: no importer can repair the
    # block, and accepting it seeds a stored copy later nodes refuse.
    # Pre-rung replay is byte-identical. ``None`` (the default) keeps the
    # rule unarmed: activation is a fleet-uniform operator pin.
    state_transition_v52_height: int | None = None

    # v53 (#5300, AUDIT-BN-UNSIGNED-REJECTED-TXS): at or above this height the
    # import re-validates every ``rejected_txs`` entry the block metadata
    # carries before replicating it. The metadata is unsigned — outside the
    # signed header and the block hash — so a relay can inject fabricated
    # entries into served copies, and the #5070 stranded-stake repair treats
    # any entry as chain-attested death proof. Verification ignores the
    # free-text reason (unsigned noise) and asks the terminal-death property
    # directly: the sender's confirmed nonce in post-application state has
    # passed the stamped nonce — a slot that can never be retried. Entries
    # without that proof are stripped from what the node stores and acts on:
    # metadata becomes a hint that triggers verification, never evidence.
    # Fail closed per the validator ruling: deaths without a reproducible
    # terminal proof never count as death proof — stranded stakes for those
    # shapes stay stranded rather than dying on fabricated evidence.
    state_transition_v53_height: int | None = None

    # v54 (#5306, AUDIT-BN-BRIDGE-CREDIT-FIELDS-MOVED-1): at or above this
    # height the importer canonicalizes the stored payload of BRIDGE_REFUND /
    # BRIDGE_RELEASE rows — semantic fields the signature resolves
    # payload-first-then-top-level are copied into the payload when absent
    # there, so the two valid wire forms of the same logical tx store
    # identically. Pre-rung the verbatim store is consensus truth: a node
    # receiving a moved-field copy stored a payload the payload-only readers
    # (refund dedup, release dedup, finalizer, confirm, reconcile) are blind
    # to, putting the transfer back to pending — the audit's double-pay —
    # and disagreeing with honest-copy nodes about a second credit, the
    # chain split. The full delivered form survives in ``envelope`` either
    # way; payload-first priority matches the signature resolution exactly.
    # Pre-rung replay byte-identical. ``None`` (the default) keeps the rung
    # dormant.
    state_transition_v54_height: int | None = None

    # v55 (#5309, AUDIT-BN-VALIDATOR-REMOVAL-UNHASHED-1): the
    # ``validator_deactivation`` table joins the committed side-table hash
    # set. Pre-rung a validator removal applied on one node and skipped on
    # another diverged the table with no block ever refused — invisible
    # until chain slashing arms and the divergent sets produce divergent
    # consensus. The table is written only inside apply as a pure function
    # of the sealed tx (single writer, the marker handler), so the aux
    # check stays verifiable; it is empty fleet-wide at registration, so a
    # rung pinned before the first marker is ever written transitions the
    # hash cleanly. ``None`` (the default) keeps the rung dormant — and it
    # MUST be pinned before ``CONSENSUS_CHAIN_SLASHING_ENABLED`` is armed
    # anywhere: arming slashing without the hash leg means silent divergent
    # validator sets, exactly the failure this rung exists to prevent.
    state_transition_v55_height: int | None = None

    state_transition_v46_height: int | None = None

    # v45 (#5162, AUDIT-BN-PROPOSE-SAME-BLOCK-ORDER-1): at or above this height
    # the sealed-propose execution binding orders same-height candidates by
    # ``nonce DESC, tx_hash DESC`` instead of physical row order. Pre-rung two
    # PROPOSEs for one id sealed in the same block resolve by insertion order,
    # which is not canonical across nodes (a transaction first rejected on one
    # node and sealed later inserts in a different position there), so two
    # nodes can disagree about the same EXECUTE's validity — a silent fork
    # surface. Post-rung the highest-nonce row wins — the sender's last sealed
    # intent, coherent with the in-block ascending-nonce application order —
    # and the hash closes totality, so resolution is a pure function of the
    # canonical rows. v44 is #5164's sibling audit row in flight; the cascade
    # skips unset numbers so the gap is harmless in either landing order.
    # Pre-rung replay byte-identical. ``None`` (the default) keeps the rung
    # dormant.
    state_transition_v45_height: int | None = None
    # #5189 (AUDIT-IPFS-SUB-STORAGE-NOT-ENFORCED-1): an IPFS subscription
    # renewal re-books the declared quota instead of adding to whatever the
    # row already accumulated. Pre-rung the blind add is consensus truth —
    # book 1 PiB briefly, renew with 1 byte for years and the record keeps
    # the PiB — so stored history replays byte-identically only below the
    # rung. The single-row accumulator cannot represent overlapping piecewise
    # bookings; replacement is the coherent approximation (the expiry merge
    # is untouched — the time side is #5038's row). ``None`` (the default)
    # keeps the rung dormant.
    # v44 (#5164, AUDIT-BC-PAYLOAD-BLOCK-DROP-1): at or above this height
    # validation applies strict typing and overflow/text safety to the four
    # payload fields whose apply-time failure class killed block proposals
    # pre-#5164-part-1 — AGENT_SESSION_GRANT ``expires_at_height``/``agent_id``
    # and GPU_REGISTER ``memory_gb``/``model``. Strictly-typed integers must
    # fit the int64 storage domain (2**63 raised OverflowError at the SQLite
    # bind), text fields must be UTF-8 encodable (a lone surrogate raised
    # UnicodeEncodeError at the flush) and stay within the 128-char bound the
    # session module already documents. Pre-rung shapes replay byte-identical:
    # the verdicts return None below the rung exactly like v37. ``None`` (the
    # default) keeps the rung dormant.
    state_transition_v44_height: int | None = None

    # v47 (#5038, AUDIT-IPFS-SUB-RENEWAL-LOSES-TIME-1): at or above this height
    # an IPFS subscription renewal stacks the paid time instead of merging it
    # away — the expiry extends from ``max(old_expiry, current)`` by exactly
    # the paid duration, so renewing early never throws away time still left,
    # while an expired subscription still starts fresh (dead time never
    # resurrects). Pre-rung arithmetic replays byte-identically: the legacy
    # ``max(old_expiry, current + duration)`` merge is what stored history
    # (and the post-69650 live era, where v44 activated bare) is built on.
    # The quota side is unchanged by this rung — #5189's re-booking already
    # activated at v44 — so the composed post-rung truth is the union: time
    # stacks AND quota re-books. This row could not join v44: v45/v46 armed
    # at 69650 cumulatively carry v44 live, so a v44-keyed change landing
    # after that block would rewrite validation of already-sealed heights
    # (#5246). ``None`` (the default) keeps the rung dormant — the fleet pin
    # is the operator's act once every validator runs the code, exactly like
    # the rungs above.
    state_transition_v47_height: int | None = None

    # #2257: node-local reconciler for stale ``pending`` bridge transfer rows.
    # Bookkeeping only (no tx, no consensus effect). Off by default; with
    # ``dry_run`` on (default) it only logs what it would change.
    bridge_reconcile_enabled: bool = False
    bridge_reconcile_dry_run: bool = True
    bridge_reconcile_grace_seconds: int = 600
    bridge_reconcile_unsealed_horizon_seconds: int = 7200
    # #2469: when the target chain's store is not local, the confirm_time
    # backfill may ask the producing chain's rpc (CHAIN_SYNC_SOURCES) for
    # the sealed-release outcome instead of leaving confirm_time NULL.
    bridge_reconcile_remote_evidence_enabled: bool = True
    # #1298 I3b domain separation: at or above this height, block-proposal
    # and block-attestation signatures use domain-separated preimages
    # (aitbc-consensus-v1:block_proposal / :block_attestation) so a signature
    # minted for one purpose can never verify for the other. ``None`` keeps
    # every sign/verify path byte-identical to pre-activation (historical
    # replay preserved). Activation is an operator pin set fleet-wide only
    # after all nodes run a build that understands the new preimages —
    # a mixed fleet would refuse each other's signatures and fork.
    consensus_domain_separation_height: int | None = None
    # #1298 dual-accept migration window (design v2.2 CARD5 / v2.6): while the
    # message height sits in [consensus_domain_separation_height, this value),
    # ATTESTATION-channel verification accepts EITHER the domain-separated
    # preimage or the legacy shared preimage, so stragglers still minting
    # pre-domain signatures keep counting while the fleet converges. At
    # heights >= this value only the domain preimage verifies; below the
    # activation height only the legacy preimage does (unchanged). The gate
    # is height-derived, never wall-clock. ``None`` (the default) opens no
    # window — legacy attestations verify only below the activation height
    # (hard cutover). A value <= the activation height is an empty window,
    # equivalent to unset. Proposal signatures NEVER dual-accept: at/above
    # the activation height they require the proposal domain regardless of
    # this setting.
    consensus_legacy_attestation_until_height: int | None = None

    def get_db_path(self, chain_id: str = "") -> Path:
        """Get database path for a specific chain.

        Args:
            chain_id: Chain ID to get path for. If empty, uses self.chain_id or default.

        Returns:
            Path to chain-specific database file.
        """
        # Resolve chain_id: parameter > settings > environment > empty
        resolved_chain_id = chain_id or self.chain_id or os.getenv("CHAIN_ID", "")

        # The "legacy path" fallback that used to sit here was `Path("/var/lib/aitbc/data") /
        # chain_id / "chain.db"` -- byte for byte what this expression produced, since DATA_DIR
        # was that literal. It could never be reached. Now that DATA_DIR follows
        # AITBC_DATA_DIR, keeping it would have been worse than dead: a run pointed at a
        # temporary directory would have fallen back to the deployed one (V23-73).
        return DATA_DIR / "data" / resolved_chain_id / "chain.db"

    @model_validator(mode="before")
    @classmethod
    def _inject_credential_secrets(cls, data: Any) -> Any:
        from aitbc.utils.credentials import credential_secret

        if not isinstance(data, dict):
            return data
        for env_name, field_name in _CREDENTIAL_SECRET_FIELDS.items():
            secret = credential_secret(env_name)
            if secret is not None:
                data[field_name] = secret
        return data

    @model_validator(mode="after")
    def _default_supported_chains(self) -> ChainSettings:
        """Default supported_chains to chain_id when empty.

        Without this, when SUPPORTED_CHAINS is unset the island ID is
        constructed as ``"-island"`` (empty string + suffix). Defaulting
        to ``chain_id`` produces a valid island ID like
        ``"ait-localnet-island"``.
        """
        if not self.supported_chains.strip():
            self.supported_chains = self.chain_id
        return self

    @model_validator(mode="after")
    def _guard_chain_env_file_mismatch(self) -> ChainSettings:
        """#4440: surface a CHAIN_ID disagreement between the pydantic
        ``env_file`` and the effective settings.

        ``env_file`` defaults to ``/etc/aitbc/blockchain.env`` — the MAIN
        chain's file — so every ``ChainSettings`` key the process does not
        set itself silently inherits main-chain values (the #4440 island
        stall: the #4097 gossip-auth flip sat latent in the island units
        until their next restart). A ``CHAIN_ID`` mismatch between the env
        file and the effective settings is the signature of that leak, and
        it is invisible in ``/proc/<pid>/environ``. Warn, don't refuse:
        island units installed as file copies (#4437) only pick the unit
        pin up after the operator replaces them, and a hard refusal would
        strand their next restart.
        """
        import logging
        import re

        logger = logging.getLogger(__name__)
        if _CHAIN_ENV_FILES:
            logger.info("ChainSettings env_file: %s", ", ".join(_CHAIN_ENV_FILES))
        env_chain_id = ""
        for env_path in _CHAIN_ENV_FILES:
            try:
                lines = Path(env_path).read_text().splitlines()
            except OSError:
                continue
            for line in lines:
                m = re.match(r'^\s*(?:export\s+)?CHAIN_ID\s*=\s*"?([^"\n#]*)"?\s*$', line)
                if m:
                    env_chain_id = m.group(1).strip()
        if env_chain_id and self.chain_id and env_chain_id != self.chain_id:
            logger.error(
                "ChainSettings env_file CHAIN_ID=%s disagrees with effective "
                "chain_id=%s — settings keys absent from the process "
                "environment are being inherited from the wrong chain's env "
                "file (#4440). Pin AITBC_CHAIN_ENV_FILE to the chain's own "
                "env file in the unit.",
                env_chain_id,
                self.chain_id,
            )
        return self

    @model_validator(mode="after")
    def _warn_scattered_rung_heights(self) -> ChainSettings:
        """#5131: rung heights have one home — the canonical blockchain env
        file. v35/v32 sat only in ``aitbc-blockchain-node.env`` while tools
        and the RPC read only ``blockchain.env``, so they resolved post-rung
        heights under pre-rung rules (AUDIT-BN-V35-PIN-NODE-ONLY-1). Scan the
        sibling env files at every startup and make the next wrong-file pin
        loud instead of invisible. Never raises — a consistency warning must
        not crash startup."""
        import logging as _logging

        from .config_env import warn_scattered_rung_heights

        for env_path in _CHAIN_ENV_FILES:
            try:
                warn_scattered_rung_heights(env_path)
            except Exception:  # noqa: BLE001
                _logging.getLogger(__name__).debug("rung scatter check failed for %s", env_path, exc_info=True)
        return self

    @model_validator(mode="after")
    def _pin_block_scoped_preregistered_transactions(self) -> ChainSettings:
        """Refuse ``BLOCK_SCOPED_PREREGISTERED_TRANSACTIONS=false`` at startup.

        The non-block-scoped bridge path writes committed tables (``account``,
        ``transaction``) directly, outside block apply — the pre-v14 behaviour
        the flag replaced. An env flip on a live node silently re-opens that
        committed-write escape with no check able to see it, so it is refused
        here rather than warned. The legacy path survives only as a test
        mode: tests patch the attribute post-construction (no
        ``validate_assignment``), never via env.
        """
        if not self.block_scoped_preregistered_transactions:
            raise ValueError(
                "block_scoped_preregistered_transactions=false is refused: the "
                "non-block-scoped bridge path mutates committed tables outside "
                "block apply (test-only via monkeypatched settings)"
            )
        return self

    @model_validator(mode="after")
    def _assert_bridge_redrive_within_refund_age(self) -> ChainSettings:
        """#4459: the whole release re-drive window must fit inside the refund
        age gate.

        ``_maybe_redrive_rejected_release`` resubmits a dead BRIDGE_RELEASE
        up to ``bridge_release_redrive_max_attempts`` times spaced
        ``bridge_release_redrive_interval_seconds`` apart (plus one
        ``bridge_monitor_interval`` pass period for detection), and the
        refund gate re-arms ``bridge_refund_postfinality_min_age_seconds``
        from the last attempt. If the configured window can outlive the age
        gate, a refund can be admitted while a re-driven credit is still in
        flight — both can seal. Refuse the combination at startup.
        """
        min_age = float(getattr(self, "bridge_refund_postfinality_min_age_seconds", 3600))
        if min_age <= 0:
            return self
        window = float(getattr(self, "bridge_release_redrive_max_attempts", 5)) * float(
            getattr(self, "bridge_release_redrive_interval_seconds", 300)
        ) + float(getattr(self, "bridge_monitor_interval", 60))
        if window >= min_age:
            raise ValueError(
                f"bridge release re-drive window ({window:.0f}s = "
                "bridge_release_redrive_max_attempts * bridge_release_redrive_interval_seconds "
                "+ bridge_monitor_interval) must stay below "
                f"bridge_refund_postfinality_min_age_seconds ({min_age:.0f}s) — otherwise a "
                "refund can be admitted while a re-driven release is still pending"
            )
        return self

    @model_validator(mode="after")
    def _warn_implicit_lower_rung_activation(self) -> ChainSettings:
        """Warn when a pinned rung silently switches on lower unset rungs (#5246).

        Pins are cumulative — ``get_block_version_for_height`` returns the
        highest rung whose height is reached — so pinning v46 while v43/v44
        carry no height takes the chain v42 straight to v46 and the v43/v44
        rules go live with no decision of their own. That is exactly what
        the v45/v46=69650 arming did, and nobody was warned because the
        masked-pin check (#5134) only covers pins that are set and dead,
        not lower rungs missing entirely.

        Warn-only, never refuse — restarts on hosts carrying the
        configuration must not break (same rationale as #5134). Two
        deliberate exclusions keep the signal clean:

        - An unset lower rung with a baked live rung anywhere above it is
          already implied by the baked table itself — v15/v16 carry no
          heights, but their implicit activation at v17's baked 8900 is
          chain history (the v13/v14 vs v17/v18 supersession class); v3/v6
          baked at 0 sit under baked v4/v5/v7 the same way. Re-reporting
          baked history on every start would drown the operator-created
          cases the warning exists for.

        Activators are not restricted to explicitly pinned rungs, and the
        distinction is provably hollow: a baked live rung above an unset
        rung IS baked cover for it, so the exclusion already silences every
        case the restriction would — restricting activators could never
        change any output. (The mutation matrix proved it: the mutant
        survived every pin.)
        """
        import logging

        rungs = [v for v in state_transition_rung_versions() if v >= 3]
        names = {v: f"state_transition_v{v}_height" for v in rungs}
        height = {v: getattr(self, names[v]) for v in rungs}
        live = {v: height[v] for v in rungs if height[v]}
        if not live:
            return self

        def baked_live(v: int) -> bool:
            return bool(ChainSettings.model_fields[names[v]].default)

        rows = []
        for v in rungs:
            if height[v]:
                continue
            if any(baked_live(u) for u in rungs if u > v):
                continue
            activators = sorted((h, u) for u, h in live.items() if u > v)
            if activators:
                rows.append((v, *activators[0]))
        if not rows:
            return self
        logger = logging.getLogger(__name__)
        for v, h, u in rows:
            logger.warning(
                "STATE_TRANSITION_V%d_HEIGHT is unset while "
                "STATE_TRANSITION_V%d_HEIGHT=%s is pinned: rung pins are "
                "cumulative and the highest reached rung wins, so the v%d "
                "rules activate implicitly at block %s together with v%d — "
                "pin v%d at its own height deliberately, or record the "
                "implicit activation as a decision",
                v,
                u,
                h,
                v,
                h,
                u,
                v,
            )
        return self

    @model_validator(mode="after")
    def _warn_masked_state_transition_pins(self) -> ChainSettings:
        """Warn when an explicitly pinned rung can never take effect (#3994).

        Pins are cumulative: ``get_block_version_for_height`` returns the
        highest rung whose height is reached, so a lower pin is masked
        wherever a higher rung's height is already at or below its own —
        the #3983 wave pinned V28=46125 while V29=34868 was already live,
        leaving V28 dead. Only explicitly-set fields are checked: the baked
        historical defaults (v13/v14 vs the v17/v18 literals) are
        intentionally superseded and would warn on every start. Warn-only —
        refusing would break restarts on hosts still carrying masked pins.
        """
        import logging

        # #5134: the scan covers every rung the model knows (v2 excepted — its
        # semantics invert, heights below its threshold run v1) — pre-fix
        # ``range(3, 34)`` left v34+ invisible, so a v35 pin masked by a
        # mistaken v39 pin warned nobody.
        pinned = {v: getattr(self, f"state_transition_v{v}_height") for v in state_transition_rung_versions() if v >= 3}
        pinned = {v: h for v, h in pinned.items() if h}
        masked = []
        for v, height in pinned.items():
            if f"state_transition_v{v}_height" not in self.model_fields_set:
                continue
            # #4569: strict inequality — a covering rung at the SAME height is
            # agreement, not conflict (genesis-era declarations like V3=1,
            # V11=1, V12=1 all mean "live from the start"). Version resolution
            # is identical with or without the pinned rung and nothing is
            # mis-gated, so there is nothing to warn about.
            covering = [(u, pinned[u]) for u in pinned if u > v and pinned[u] < height]
            if covering:
                u, cover_height = max(covering)
                masked.append((v, height, u, cover_height))
        if not masked:
            return self
        logger = logging.getLogger(__name__)
        for v, height, u, cover_height in masked:
            logger.warning(
                "STATE_TRANSITION_V%d_HEIGHT=%s is masked by "
                "STATE_TRANSITION_V%d_HEIGHT=%s: pins are cumulative and the "
                "highest reached rung wins, so this pin is dead for version "
                "resolution. Do NOT remove it blindly (#4569): rpc gates may "
                "read the pin directly (escrow era logic, tx admission), and "
                "the baked default underneath can differ sharply — re-pin the "
                "true activation height or prove the pin consumer-free first",
                v,
                height,
                u,
                cover_height,
            )
        return self

    @classmethod
    def get_genesis_candidates(cls, chain_id: str) -> list[str]:
        """Get genesis file candidates for a specific chain ID"""
        return [
            str(DATA_DIR / "data" / "genesis.json"),
            f"{DATA_DIR}/data/{chain_id}/genesis.json",
            f"{DATA_DIR}/data/{os.getenv('CHAIN_ID', '')}/genesis.json",
        ]

    @field_validator("chain_configs", mode="before")
    @classmethod
    def parse_chain_configs(cls, v: dict[str, str] | str) -> dict[str, str]:
        """Validate chain_configs dict. Values are raw config strings
        parsed later by ChainConfigParser at point of use."""
        if not v:
            return {}
        if isinstance(v, str):
            import json

            try:
                parsed = json.loads(v)
            except json.JSONDecodeError:
                raise ValueError(f"chain_configs must be a dict or JSON string, got: {v}") from None
            if not isinstance(parsed, dict):
                raise ValueError(f"chain_configs must parse to a dict, got: {type(parsed)}") from None
            v = parsed
        # Validate each value is a non-empty string
        from aitbc.utils.chain_config import ChainConfigParser

        for chain_id, config_str in v.items():
            if not isinstance(config_str, str):
                raise ValueError(f"chain_configs['{chain_id}'] must be a string, got: {type(config_str)}")
            if config_str.strip():
                ChainConfigParser.parse(config_str)
        return v

    @field_validator("chain_sync_sources")
    @classmethod
    def validate_chain_sync_sources(cls, v: str) -> str:
        """Fail fast on malformed CHAIN_SYNC_SOURCES at startup (v0.6.3)."""
        if not v or not v.strip():
            return v
        seen: set[str] = set()
        for pair in v.split(","):
            pair = pair.strip()
            if not pair:
                continue
            parts = pair.split(":", 1)
            if len(parts) != 2:
                raise ValueError(f"Invalid CHAIN_SYNC_SOURCES entry: '{pair}'. Expected 'chain_id:url'")
            chain_id, url = parts[0].strip(), parts[1].strip()
            if not chain_id or not url:
                raise ValueError(f"Invalid CHAIN_SYNC_SOURCES entry: '{pair}'. Empty chain_id or url")
            if chain_id in seen:
                raise ValueError(f"Duplicate chain_id in CHAIN_SYNC_SOURCES: '{chain_id}'")
            seen.add(chain_id)
        return v

    @field_validator("island_registry")
    @classmethod
    def validate_island_registry(cls, v: str) -> str:
        """Fail fast on malformed ISLAND_REGISTRY at startup (v0.6.3)."""
        if not v or not v.strip():
            return v
        seen: set[str] = set()
        for entry in v.split(","):
            entry = entry.strip()
            if not entry:
                continue
            parts = entry.split(":")
            if len(parts) < 3:
                raise ValueError(f"Invalid ISLAND_REGISTRY entry: '{entry}'. Expected 'island_id:chain_id:hub_url'")
            island_id = parts[0].strip()
            if not island_id:
                raise ValueError(f"Invalid ISLAND_REGISTRY entry: '{entry}'. Empty island_id")
            if island_id in seen:
                raise ValueError(f"Duplicate island_id in ISLAND_REGISTRY: '{island_id}'")
            seen.add(island_id)
        return v

    @field_validator("gossip_backends")
    @classmethod
    def validate_gossip_backends(cls, v: str) -> str:
        """Fail fast on malformed GOSSIP_BACKENDS at startup (v0.6.3)."""
        if not v or not v.strip():
            return v
        seen: set[str] = set()
        for entry in v.split(","):
            entry = entry.strip()
            if not entry:
                continue
            parts = entry.split(":", 1)
            if len(parts) != 2:
                raise ValueError(f"Invalid GOSSIP_BACKENDS entry: '{entry}'. Expected 'chain_id:redis://url'")
            chain_id = parts[0].strip()
            if not chain_id:
                raise ValueError(f"Invalid GOSSIP_BACKENDS entry: '{entry}'. Empty chain_id")
            if chain_id in seen:
                raise ValueError(f"Duplicate chain_id in GOSSIP_BACKENDS: '{chain_id}'")
            seen.add(chain_id)
        return v

    @field_validator("bridge_islands")
    @classmethod
    def validate_bridge_islands(cls, v: str) -> str:
        """Validate bridge_islands CSV format: UUIDs only, no spaces, no empty entries (v0.6.3)."""
        if not v or not v.strip():
            return v
        islands = [i.strip() for i in v.split(",") if i.strip()]
        if len(islands) != len(set(islands)):
            raise ValueError(f"Duplicate island_id in bridge_islands: '{v}'")
        for island_id in islands:
            if " " in island_id:
                raise ValueError(f"Invalid bridge_islands entry: '{island_id}'. No spaces allowed (use UUID format)")
        return v

    @model_validator(mode="after")
    def _scale_the_proposer_round_to_the_heartbeat(self) -> ChainSettings:
        """Size the round window from the heartbeat unless it was set explicitly.

        The window has to clear the longest gap a healthy network leaves
        between blocks, or an ordinary late block is attributed to the next
        round and its proposer is skipped. That gap is set by
        ``max_empty_block_interval``, so a constant here and a per-deployment
        heartbeat there are free to drift apart -- and had: 300s against the
        deployed 60s heartbeat, on a chain measured producing a block every
        62-72s, meant a validator going dark cost five minutes on every height
        it owned. Aligning the round with the heartbeat (rather than 2x) means
        a silent proposer is skipped within one heartbeat cycle instead of two.
        """
        if "consensus_proposer_round_seconds" not in self.model_fields_set:
            # Align the round window with the heartbeat interval, not 2x it.
            # The C-2 live exercise found that a 120s round vs 60s heartbeat
            # stalls the chain for 2 full heartbeats when a proposer is silent,
            # because the round does not advance until 120s but the heartbeat
            # fires at 60s — and the heartbeat cannot be produced because the
            # round-0 proposer is the one that is dead. Setting the round to
            # the heartbeat interval means the round advances at the same
            # moment the heartbeat would fire, handing the slot to the next
            # validator within one heartbeat cycle.
            self.consensus_proposer_round_seconds = max(30, self.max_empty_block_interval)
        return self

    @model_validator(mode="after")
    def _resolve_validate_signatures(self) -> ChainSettings:
        """If SYNC_VALIDATE_SIGNATURES_SKIP_UNTIL is a future timestamp, disable validation.

        Both outcomes are logged. Turning proposer-signature validation off is a
        security-relevant change that used to happen silently, so a stale value
        left over from a past migration was invisible; a malformed value fails
        closed, which is the safe direction but is just as easy to miss.

        In production the kill-switch is additionally horizon-limited: a
        skip-until more than 48h out is almost certainly an operator mistake
        or a leftover from a long-forgotten incident, so the node refuses to
        start rather than run with signature validation off indefinitely.

        #4071: honoring the skip also requires the explicit second flag
        ``SYNC_VALIDATE_SIGNATURES_ALLOW_SKIP`` — the same two-flag guard as
        the wallet's ``WALLET_ALLOW_AUTH_DISABLED`` (#3305). A stray env line
        can no longer drop proposer-signature validation on its own; the
        node refuses to start and names the missing flag.
        """
        if not self.sync_validate_signatures or not self.sync_validate_signatures_skip_until:
            return self
        # Imported locally: this validator runs while the module is still being
        # imported, before aitbc_chain.logger can be safely pulled in.
        import logging

        from aitbc.utils.env import is_production

        logger = logging.getLogger(__name__)
        try:
            from datetime import UTC, datetime, timedelta

            skip_until = datetime.fromisoformat(self.sync_validate_signatures_skip_until)
            # Naive timestamps are read as UTC — a naive/aware comparison would
            # otherwise raise TypeError outside the ValueError guard below.
            if skip_until.tzinfo is None:
                skip_until = skip_until.replace(tzinfo=UTC)
        except ValueError:
            logger.warning(
                "SYNC_VALIDATE_SIGNATURES_SKIP_UNTIL=%r is not a valid ISO timestamp; "
                "leaving block proposer signature validation ENABLED",
                self.sync_validate_signatures_skip_until,
            )
            return self
        if datetime.now(UTC) >= skip_until:
            return self
        if os.getenv("SYNC_VALIDATE_SIGNATURES_ALLOW_SKIP", "").strip().lower() not in ("1", "true", "yes", "on"):
            raise ValueError(
                "SYNC_VALIDATE_SIGNATURES_SKIP_UNTIL="
                f"{self.sync_validate_signatures_skip_until} would disable block proposer signature "
                "validation; set SYNC_VALIDATE_SIGNATURES_ALLOW_SKIP=1 to confirm — one env line "
                "must not silently drop signature checks (#4071)"
            )
        horizon = skip_until - datetime.now(UTC)
        if is_production() and horizon > timedelta(hours=48):
            raise ValueError(
                "SYNC_VALIDATE_SIGNATURES_SKIP_UNTIL="
                f"{self.sync_validate_signatures_skip_until} disables block proposer signature "
                f"validation for {horizon.days} days; production nodes may skip at most 48h"
            )
        self.sync_validate_signatures = False
        logger.warning(
            "Block proposer signature validation is DISABLED by "
            "SYNC_VALIDATE_SIGNATURES_SKIP_UNTIL=%s; it re-enables itself after that time",
            self.sync_validate_signatures_skip_until,
        )
        return self

    @model_validator(mode="after")
    def _guard_unsafe_uc_flag_combinations(self) -> ChainSettings:
        """Refuse (production) or warn about UC flag combinations measured to freeze the chain (#1722).

        Non-consensus: it reads settings only and changes no default. Source: the #1301
        armed-combo matrix (c29699).

        TEMPORARY -- remove or invert when ``unavail_prewarm_enabled`` (#1701) lands. Prewarm
        stamps the header after the UC wait, which makes the evidence + collect window
        independent of ``attestation_header_max_age_seconds``; until then the bound below is
        what keeps an armed UC from refusing every attestation as ``stale_header``.
        """
        import logging

        from aitbc.utils.env import is_production

        errors, warnings = uc_combo_findings(self)
        logger = logging.getLogger(__name__)
        for message in warnings:
            logger.warning("UC flag guard: %s", message)
        if errors and is_production():
            raise ValueError("unsafe UC flag combination: " + "; ".join(errors))
        for message in errors:
            logger.warning("UC flag guard (refused in production): %s", message)
        return self

    @model_validator(mode="after")
    def _guard_pbft_without_finished_vote_protection(self) -> ChainSettings:
        """Refuse (production) or warn about PBFT armed without the finished-vote
        protections (#5319). Non-consensus: reads settings only — replay of
        existing history is byte-identical, exactly as the audit's done-when
        requires; the guard affects startup, never block validation. The
        remediation is operational: arm PBFT_VIEW_CHANGE_HEIGHT fleet-uniform
        on every validator before the height (or switch voting off)."""
        import logging

        from aitbc.utils.env import is_production

        errors, warnings = pbft_protection_findings(self)
        logger = logging.getLogger(__name__)
        for message in warnings:
            logger.warning("PBFT protection guard: %s", message)
        if errors and is_production():
            raise ValueError("pbft without finished-vote protection: " + "; ".join(errors))
        for message in errors:
            logger.warning("PBFT protection guard (refused in production): %s", message)
        return self

    def served_chain_ids(self) -> list[str]:
        """Chains this process claims to serve (``supported_chains`` CSV).

        ``supported_chains`` already defaults to ``chain_id`` when empty, so
        this is never empty on a configured node. Serving a chain still
        requires a resolvable gossip backend — see ``gossip_backend_map``.
        """
        chains = [c.strip() for c in self.supported_chains.split(",") if c.strip()]
        if not chains and self.chain_id:
            chains = [self.chain_id]
        return chains

    def gossip_shared_validator_chain_ids(self) -> set[str]:
        """Chains that deliberately share the default ``VALIDATOR_SET`` (#1259 opt-in)."""
        return {c.strip() for c in self.gossip_shared_validator_chains.split(",") if c.strip()}

    def gossip_backend_map(self) -> dict[str, str]:
        """Parsed ``GOSSIP_BACKENDS`` as ``{chain_id: url}`` (empty entries dropped).

        Entries use the ``chain_id:<url>`` grammar validated by
        ``validate_gossip_backends``; the URL may itself contain colons
        (``redis://host:port``), so only the FIRST colon separates the pair.
        """
        backends: dict[str, str] = {}
        for entry in self.gossip_backends.split(","):
            entry = entry.strip()
            if not entry:
                continue
            chain_id, _, url = entry.partition(":")
            chain_id = chain_id.strip()
            url = url.strip()
            if chain_id and url:
                backends[chain_id] = url
        return backends

    @staticmethod
    def _mesh_peer_chain_tag(entry: str) -> tuple[str | None, str]:
        """Split a ``GOSSIP_MESH_PEER_URLS`` entry into ``(chain_id, url)``.

        A chain tag is either a ``<chain_id>:`` prefix (mirroring
        ``GOSSIP_BACKENDS``; the prefix is whatever precedes the first colon
        when the entry does not start with a URL scheme, so tags for chains
        this process does not serve are simply never returned) or a
        ``?chain=<id>`` query parameter in the URL. Untagged entries return
        ``(None, entry)``. The returned URL keeps its ``?chain=`` query
        intact — the dialer preserves or re-derives it — while a
        ``<chain_id>:`` prefix is stripped.
        """
        import re

        if not re.match(r"^[A-Za-z][A-Za-z0-9+.-]*://", entry):
            prefix, sep, rest = entry.partition(":")
            if sep and prefix.strip():
                return prefix.strip(), rest.strip()
        if "?" in entry or "&" in entry:
            from urllib.parse import parse_qs, urlsplit

            parts = urlsplit(entry)
            chain = parse_qs(parts.query).get("chain", [None])[0]
            if chain:
                return chain.strip() or None, entry
        return None, entry

    def mesh_peer_urls_for_chain(self, chain_id: str | None) -> list[str]:
        """Peer URLs for one chain from ``GOSSIP_MESH_PEER_URLS``.

        ``chain_id=None`` returns only UNTAGGED entries — the default chain's
        mesh. Tagged entries (``?chain=<id>`` or ``<chain_id>:`` prefix) are
        consumed by the per-chain broker registry (#1159) and must not leak
        into another chain's peer set.
        """
        urls: list[str] = []
        for raw in self.gossip_mesh_peer_urls.split(","):
            entry = raw.strip()
            if not entry:
                continue
            tag, url = self._mesh_peer_chain_tag(entry)
            if tag == chain_id:
                urls.append(url)
        return urls

    def mesh_peer_url_list(self) -> list[str]:
        """Parsed ``GOSSIP_MESH_PEER_URLS`` (empty entries dropped).

        Untagged entries only — chain-tagged peers belong to their own
        chain's broker registry entry (#1159).
        """
        return self.mesh_peer_urls_for_chain(None)

    def mesh_peer_urls_for_service(self, chain_id: str | None) -> list[str]:
        """Peer URLs a service path should dial for ``chain_id`` (#1260).

        Strict convention (Director ruling on #1260): the default chain's
        peers are the UNTAGGED ``GOSSIP_MESH_PEER_URLS`` entries; any other
        chain's peers are the entries tagged with that chain (``<chain>:``
        prefix or ``?chain=<id>``). ``chain_id=None`` resolves to the default
        chain. This is the same split ``_backend_for_chain`` applies to the
        gossip broker registry.
        """
        if chain_id is None or chain_id == self.chain_id:
            return self.mesh_peer_url_list()
        return self.mesh_peer_urls_for_chain(chain_id)

    def gpu_retired_id_set(self) -> frozenset[str]:
        """Parsed ``GPU_RETIRED_IDS`` (empty entries dropped)."""
        return frozenset(i.strip() for i in self.gpu_retired_ids.split(",") if i.strip())


def state_transition_rung_versions() -> list[int]:
    """Every state-transition rung version the settings model knows, derived
    from the field names themselves (#5134).

    Both consumers of the rung set — the version cascade in
    ``get_block_version_for_height`` and the masked-pin startup warning —
    iterated hand-bumped magic ranges that drifted independently of the
    fields (the warning stopped at v33 while the cascade reached v43).
    Deriving from ``model_fields`` ends the drift structurally: a new
    ``state_transition_vN_height`` field is in range for both consumers the
    moment it exists, and there is no ceiling left to forget.
    """
    import re

    versions = []
    for name in ChainSettings.model_fields:
        m = re.fullmatch(r"state_transition_v(\d+)_height", name)
        if m:
            versions.append(int(m.group(1)))
    return sorted(versions)


settings = ChainSettings()


def legacy_attestation_dual_accept_open(height: int | None, cfg: ChainSettings = settings) -> bool:
    """#1298: whether ``height`` sits inside the bounded dual-accept window.

    True iff both ``consensus_domain_separation_height`` (H) and
    ``consensus_legacy_attestation_until_height`` (S) are armed and
    ``H <= height < S``. Inside the window attestation-channel verification
    accepts legacy shared-preimage signatures alongside domain-separated
    ones; at ``height >= S`` (or when S is unset) only the domain preimage
    verifies at/above H, and below H only the legacy preimage does.
    Proposal verification never consults this — it has no dual-accept.
    """
    if height is None:
        return False
    activation = cfg.consensus_domain_separation_height
    until = cfg.consensus_legacy_attestation_until_height
    if activation is None or until is None:
        return False
    return activation <= height < until


def bridge_header_signature_domains(height: int | None, channel: str, cfg: ChainSettings = settings) -> list[str | None]:
    """#1521: preimages a bridge proof's header-message signatures may verify under.

    Bridge proofs carry the sealed block's consensus signature plus validator
    attestations over the same canonical header message. Since #1298 those
    are domain-separated at/above ``consensus_domain_separation_height``:
    the proposer signature lives under ``DOMAIN_BLOCK_PROPOSAL`` and
    validator attestations under ``DOMAIN_BLOCK_ATTESTATION`` — inside the
    bounded dual-accept window legacy attestation preimages still verify.
    Below the activation height, or while it is unset, only the legacy
    preimage is valid — byte-identical to pre-#1298 behaviour.

    ``channel`` is ``"proposal"`` (the block's own signature — hard cutover,
    no dual-accept, mirroring consensus) or ``"attestation"`` (validator
    signatures — dual-accept inside the window, mirroring consensus).
    ``None`` entries mean the legacy shared preimage.
    """
    from aitbc.crypto.consensus_signing import DOMAIN_BLOCK_ATTESTATION, DOMAIN_BLOCK_PROPOSAL

    activation = cfg.consensus_domain_separation_height
    if activation is None or height is None or height < activation:
        return [None]
    if channel == "proposal":
        return [DOMAIN_BLOCK_PROPOSAL]
    domains: list[str | None] = [DOMAIN_BLOCK_ATTESTATION]
    if legacy_attestation_dual_accept_open(height, cfg):
        domains.append(None)
    return domains


def bridge_header_signing_domain(height: int | None, channel: str, cfg: ChainSettings = settings) -> str | None:
    """#1521: the single domain a NEW bridge-proof signature at ``height`` mints under.

    Returns ``None`` for the legacy shared preimage (pre-activation), else the
    channel's domain tag — ``DOMAIN_BLOCK_PROPOSAL`` for the block signature
    slot, ``DOMAIN_BLOCK_ATTESTATION`` for validator signature slots.
    """
    return bridge_header_signature_domains(height, channel, cfg)[0]


def is_block_producer(cfg: ChainSettings = settings) -> bool:
    """Whether this node produces blocks — hub mode or a configured PBFT validator.

    Producers derive state by applying blocks; follower state sync must never
    overwrite their account table (incident 27207, 2026-09-28). Same predicate
    as main.py's "Running as block producer" gate.
    """
    return cfg.blockchain_mode == "hub" or bool(
        cfg.multi_validator_consensus_enabled and cfg.validator_set and cfg.proposer_id and cfg.proposer_key
    )
