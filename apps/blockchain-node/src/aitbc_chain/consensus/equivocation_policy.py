"""Equivocation policy (#1274, EQUIV-XROUND-1) — what counts as slashable evidence.

Audit-Director ruling (#1274 comment 20233), encoded here as one pure,
DB-free, clock-free module so the recorder and the on-chain gate cannot drift:

1. Two signatures by the same validator over *different* hashes at the *same*
   height are equivocation evidence **across rounds** — in the legacy format
   (``round_in_payload`` false, no round filter) and in the round-bound format
   alike. Differing rounds never downgrade a pair to advisory. There is no
   blanket "same-round only" rule.
2. A cross-round transition is excused ("justified") **only** when the
   evidence carries an independently verifiable protocol proof that the first
   vote was legitimately released (for example a quorum-certificate barrier
   — the Phase-2 design). A timer, an age threshold, the vote-journal valve or
   an operator assertion is *not* proof: it is a local claim a validator could
   make about itself, and the gate must not accept it.
3. Evidence that is not justified retains its consensus-visible consequence
   (the DOUBLE_SIGN slashing record and the deactivation gate's acceptance).

Today the registry of verifiable unlock proofs is **empty**, so every pair
stands as evidence and the gate verdicts are byte-identical to pre-#1274.
A future proof kind registers a verifier in :data:`UNLOCK_PROOF_VERIFIERS`;
because that changes the replayed verdict of a transaction, the registering
change must ship behind a version-height gate (see ``AGENTS/dev-workflow.md``,
consensus apply-time rule).

Nothing here touches signature verification: signatures are still verified
by ``state.deactivation_evidence`` first; this module only decides whether a
*verified* pair is excused.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

# ``evidence["unlock_justification"] = {"kind": <registered proof kind>, ...}``
JUSTIFICATION_FIELD = "unlock_justification"


class PairClass(StrEnum):
    """Shape of a two-signature attestation equivocation pair."""

    LEGACY = "legacy"  # neither signature binds a round
    ROUND_BOUND_SAME_ROUND = "round_bound_same_round"
    ROUND_BOUND_CROSS_ROUND = "round_bound_cross_round"
    MIXED_FORMAT = "mixed_format"  # one round-bound, one legacy (e.g. proposer signature vs attestation)


def _round_in_payload(attestation: dict[str, Any]) -> bool:
    return bool(attestation.get("round_in_payload"))


def classify_attestation_pair(payload: dict[str, Any]) -> PairClass | None:
    """Classify the first two attestation records of an equivocation payload.

    Returns ``None`` when the payload carries fewer than two attestation dicts
    (a hash-only advisory record has nothing to classify).
    """
    attestations = payload.get("attestations")
    if not isinstance(attestations, list):
        return None
    records = [a for a in attestations if isinstance(a, dict)]
    if len(records) < 2:
        return None
    first, second = records[0], records[1]
    bound = (_round_in_payload(first), _round_in_payload(second))
    if bound == (False, False):
        return PairClass.LEGACY
    if bound[0] != bound[1]:
        return PairClass.MIXED_FORMAT
    if first.get("request_round") == second.get("request_round"):
        return PairClass.ROUND_BOUND_SAME_ROUND
    return PairClass.ROUND_BOUND_CROSS_ROUND


# kind -> verifier(justification) -> bool. Empty by design (see module doc).
UNLOCK_PROOF_VERIFIERS: dict[str, Callable[[dict[str, Any]], bool]] = {}


@dataclass(frozen=True)
class UcApplyContext:
    """Chain-state-only inputs for the apply-time ``uc`` proof (#1281).

    Built by the state transition from on-chain parameters and the sealed
    block time, never from this node's clock or env, so replay is deterministic.
    Absent (``None``) means the ``uc`` kind is not registered: legacy verdicts.

    #1940 ruling A (``unlock_proof_uc_evidence_time_enabled``): when the
    per-event freshness parameter is armed, the state layer builds one
    context per evidence block height — ``now`` is that block's canonical
    ``Block.timestamp`` and ``evidence_height`` names it. ``None`` keeps the
    pre-#1940 semantics: a single apply-time context for every event.
    """

    chain_id: str
    now: float
    validator_set: frozenset[str]
    max_age: float
    min_responses: int
    evidence_height: int | None = None


def _records_match_evidence_height(records: list[dict[str, Any]], ctx: UcApplyContext) -> bool:
    """#1940 ruling A guard for per-event evidence time.

    When ``ctx.evidence_height`` is set, BOTH signed records must carry a
    strictly ``int`` (never ``bool``) ``height`` equal to it and a
    ``chain_id`` equal to ``ctx.chain_id`` — otherwise a payload could
    relabel the event height and borrow a fresher block's clock for the
    cert freshness check.
    """
    for record in records:
        height = record.get("height")
        if isinstance(height, bool) or not isinstance(height, int) or height != ctx.evidence_height:
            return False
        if str(record.get("chain_id", "")) != ctx.chain_id:
            return False
    return True


def _uc_justified(payload: dict[str, Any], justification: dict[str, Any], ctx: UcApplyContext) -> bool:
    """A ``uc`` proof excuses only a cross-round pair, bound to the EARLIER vote's block."""
    if classify_attestation_pair(payload) is not PairClass.ROUND_BOUND_CROSS_ROUND:
        return False
    records = [a for a in payload.get("attestations", []) if isinstance(a, dict)][:2]
    if ctx.evidence_height is not None and not _records_match_evidence_height(records, ctx):
        return False
    first_round, second_round = records[0].get("request_round"), records[1].get("request_round")
    if not (isinstance(first_round, int) and isinstance(second_round, int)):
        return False
    if isinstance(first_round, bool) or isinstance(second_round, bool):
        return False
    locked = records[0] if first_round < second_round else records[1]
    if str(locked.get("chain_id", "")) != ctx.chain_id:
        return False
    from .unavail import verify_unavailability_cert

    ok, _reason = verify_unavailability_cert(
        justification.get("cert") or {},
        chain_id=ctx.chain_id,
        height=int(locked["height"]),
        block_hash=str(locked.get("hash", "")),
        validator_set=set(ctx.validator_set),
        now=ctx.now,
        max_age=ctx.max_age,
        min_resp=ctx.min_responses,
    )
    return ok


def justified_unlock(payload: dict[str, Any], uc_ctx: UcApplyContext | None = None) -> bool:
    """True only when the payload carries a *registered, verifying* unlock proof.

    Fails closed: no justification, an unknown kind (including ``time``,
    ``journal_valve`` and ``operator``), a malformed justification or a
    verifier that raises all mean "not justified" — the pair stands.
    """
    justification = payload.get(JUSTIFICATION_FIELD)
    if not isinstance(justification, dict):
        return False
    kind = justification.get("kind")
    if uc_ctx is not None and kind == "uc":
        try:
            return _uc_justified(payload, justification, uc_ctx)
        # fail closed: a broken proof never excuses
        except Exception:  # noqa: BLE001
            return False
    verifier = UNLOCK_PROOF_VERIFIERS.get(kind) if isinstance(kind, str) else None
    if verifier is None:
        return False
    try:
        return verifier(justification) is True
    # a broken proof must never excuse an equivocation
    except Exception:  # noqa: BLE001
        return False


def pair_stands_as_evidence(payload: dict[str, Any], uc_ctx: UcApplyContext | None = None) -> bool:
    """A signature-bearing pair is slashable evidence unless its unlock is justified."""
    return not justified_unlock(payload, uc_ctx)


# ---------------------------------------------------------------------------
# #2005 F3-C: ``view_change`` unlock kind — registered only when the state
# layer builds a :class:`VcApplyContext` (chain parameter
# ``validator_deactivation_pbft_view_change_evidence_height`` armed at the
# apply height). Until then the kind is unregistered and every
# ``pbft_cross_view_vote_equivocation`` pair stands exactly as before.
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class VcApplyContext:
    """Chain-state-only inputs for the ``view_change`` unlock proof (#2005).

    Built by the state layer per evidence sequence — never from this node's
    clock or env. ``validator_set`` is the canonical active member set at
    ``sequence - 1`` (the parent state a proposal at ``sequence`` builds
    on), so ``pbft_required_messages(len(set))`` is the VC quorum q and the
    scheduled proposer of ``(sequence, view)`` is the deterministic
    round-robin pick over the sorted set — the same schedule
    ``MultiValidatorPoA.select_proposer`` computes.
    """

    chain_id: str
    sequence: int
    validator_set: frozenset[str]


def _pbft_proposer_for(ctx: VcApplyContext, view: int) -> str | None:
    """``select_proposer(sequence, view)`` over the context's member set.

    Mirrors ``MultiValidatorPoA.select_proposer``: sorted active validators,
    index ``(block_height + view) % n``. Returns None on an empty set.
    """
    from .pbft_view_change import scheduled_proposer

    return scheduled_proposer(ctx.validator_set, ctx.sequence, view)


def view_change_justified(
    payload: dict[str, Any],
    justification: Any,
    ctx: VcApplyContext | None,
) -> bool:
    """Whether a ``view_change`` unlock proof excuses a cross-view COMMIT pair.

    ``payload`` is the ``pbft_cross_view_vote_equivocation`` evidence object
    (two signed COMMITs at one sequence, different views/hashes) and
    ``justification`` the ``unlock_justification`` field. The proof is a
    NEW_VIEW ``(h, v')`` — ``v'`` the HIGHER of the two voted views — that:

    1. is signed by ``select_proposer(h, v')`` over ``ctx.validator_set``;
    2. carries >= q valid VIEW_CHANGEs from distinct members (signatures,
       chain-bound digests and lock-commit proofs all verified by
       ``pbft_view_change.verify_new_view``);
    3. recomputes to a selection that permits the higher-view vote's hash —
       free selection permits any hash, a locked selection only the forced
       hash;
    4. binds the same ``chain_id`` and ``sequence`` as the evidence.

    Fails closed on anything malformed, missing or unverifiable.
    """
    if ctx is None or not isinstance(justification, dict):
        return False
    if justification.get("kind") != "view_change":
        return False
    nv = justification.get("new_view")
    if not isinstance(nv, dict):
        return False
    later = _cross_view_later_vote(payload, ctx.sequence)
    if later is None:
        return False
    later_view, later_hash = later
    if nv.get("view_number") != later_view:
        return False
    from .pbft_quorum import pbft_required_messages
    from .pbft_view_change import verify_new_view

    ok, _reason, kind, selected = verify_new_view(
        nv,
        ctx.validator_set,
        chain_id=ctx.chain_id,
        sequence=ctx.sequence,
        view=later_view,
        expected_sender=_pbft_proposer_for(ctx, later_view),
        required=pbft_required_messages(len(ctx.validator_set)),
    )
    if not ok:
        return False
    if kind == "free":
        return True
    # #2144: hashes compare case-insensitively like the rest of the pipeline —
    # a case-variant of the permitted hash must excuse identically.
    return kind == "locked" and selected is not None and selected.lower() == later_hash.lower()


def _cross_view_later_vote(payload: dict[str, Any], sequence: int) -> tuple[int, str] | None:
    """``(higher_view, its block_hash)`` of a cross-view evidence payload.

    ``None`` on anything malformed — the payload's ``sequence`` must equal
    the context sequence and carry at least two distinct-view signed
    commits. Same-view pairs are not cross-view evidence and never parse.
    """
    seq = payload.get("sequence")
    messages = payload.get("messages")
    if not isinstance(seq, int) or isinstance(seq, bool) or seq != sequence:
        return None
    if not isinstance(messages, list) or len(messages) < 2:
        return None
    voted: dict[int, str] = {}
    for msg in messages[:2]:
        if not isinstance(msg, dict):
            return None
        view = msg.get("view_number")
        block_hash = msg.get("block_hash")
        if not isinstance(view, int) or isinstance(view, bool) or view < 0:
            return None
        if not isinstance(block_hash, str) or not block_hash:
            return None
        voted[view] = block_hash
    if len(voted) < 2:
        return None
    later_view = max(voted)
    return later_view, voted[later_view]
