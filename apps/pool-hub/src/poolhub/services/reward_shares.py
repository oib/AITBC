"""Persistent, evidence-backed reward share ledger (#3058, #3216).

AUDIT-POOLHUB-REWARD-PIPELINE-1: ``PoolHubBlockchainClient.record_contribution``
accepts caller-asserted score/shares into an in-memory ``RewardPolicy`` —
shares that cannot survive a restart, are not shared between replicas, and
are not verified against anything. The payout path now reads ONLY the
``reward_shares`` table, and this module is the only writer.

``record_verified_share`` requires ``evidence_tx_hash``: a reference to
sealed chain data proving the work being paid for (e.g. the job's
escrow-release or receipt-claim transaction hash). The hash is stored
verbatim for audit; the caller is responsible for having verified the
evidence against the chain before calling — the function's contract is
that shares are derived from verified completion data, never self-reported.

#3216 idempotency: every call also inserts one ``reward_share_evidence`` row
keyed by ``evidence_tx_hash`` in the SAME transaction as the share
accumulation. A retried or replayed feed call hits the unique constraint
instead of adding shares twice:

- identical payload (same miner/chain/epoch/source/shares/jobs_completed)
  -> no-op; the existing ``RewardShare`` accumulator row is returned
  unchanged;
- different payload reusing the hash -> ``ValueError``. One sealed tx
  attests one share payload; a conflicting reuse is a feed bug or an
  attempt to stretch one attestation across miners, and fail-closed is the
  only safe answer.
"""

from __future__ import annotations

import logging
import re

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from ..models import Miner, RewardShare, RewardShareEvidence

logger = logging.getLogger(__name__)

# Only this source is payout-eligible today. Future verified sources add
# their own constant; anything else must not set verified=True. The payout
# path enforces the same allowlist (clients/blockchain.py) so a caller
# passing a different ``source`` here cannot mint payable rows.
VERIFIED_CHAIN_SOURCE = "verified_chain"

# Evidence hashes are chain tx hashes: "0x" + 64 hex chars (sha256 digest,
# see aitbc_chain.mempool_common.compute_tx_hash). Shape-checked here;
# existence/seal verification against the chain remains the feed-writer's
# job — this function stores the reference, it does not dereference it.
_EVIDENCE_TX_HASH_RE = re.compile(r"^0x[0-9a-fA-F]{64}$")

# Share-tuple insert races are retried this many times: each retry re-stages
# the evidence row too (the rollback undid it), and the winner's committed
# row is what the re-select accumulates onto.
_MAX_STAGE_ATTEMPTS = 3


async def _resolve_duplicate_evidence(
    session: AsyncSession,
    error: IntegrityError,
    *,
    evidence_hash: str,
    miner_id: str,
    chain_id: str,
    epoch_number: int,
    source: str,
    shares: int,
    jobs_completed: int,
) -> RewardShare:
    """Handle a lost ``reward_share_evidence`` insert race (#3216).

    The unique constraint on ``evidence_tx_hash`` fired, so a concurrent (or
    earlier) call already recorded this evidence. Identical payload -> the
    retry is a no-op and the accumulator row is returned untouched.
    Different payload -> the same sealed tx is being stretched across share
    claims; reject loudly instead of silently dropping or double-counting.

    Raises:
        IntegrityError: re-raised when the recorded evidence cannot be found
            (the violation was not the dedup constraint).
        ValueError: when the recorded payload differs from this call's.

    A missing share row is NOT corruption since #3898: the retention purge
    deletes shares+payouts while keeping evidence as the replay guard, so
    evidence-without-share is the normal settled state. The replay returns
    a transient, voided ``RewardShare`` snapshot — a no-op that cannot be
    persisted as payable.
    """
    recorded = (
        await session.execute(select(RewardShareEvidence).where(RewardShareEvidence.evidence_tx_hash == evidence_hash))
    ).scalar_one_or_none()
    if recorded is None:
        raise error
    if (
        recorded.miner_id != miner_id
        or recorded.chain_id != chain_id
        or recorded.epoch_number != epoch_number
        or recorded.source != source
        or recorded.shares != shares
        or recorded.jobs_completed != jobs_completed
    ):
        raise ValueError(
            f"evidence_tx_hash {evidence_hash} is already recorded with a different "
            "miner/chain/epoch/source/shares/jobs_completed payload — refusing to "
            "double-count or conflict one attestation"
        ) from error
    share = (
        await session.execute(
            select(RewardShare).where(
                RewardShare.miner_id == miner_id,
                RewardShare.chain_id == chain_id,
                RewardShare.epoch_number == epoch_number,
                RewardShare.source == source,
            )
        )
    ).scalar_one_or_none()
    if share is None:
        # #3898 respin: the reward retention purge deletes shares+payouts
        # but deliberately KEEPS evidence as the replay guard, so
        # evidence-without-share is now a legitimate settled state, not
        # corruption (evidence and shares are still written atomically —
        # shares can only vanish via the purge). The replay is a no-op:
        # return a transient snapshot of the recorded evidence, marked
        # voided so it can never be persisted as payable.
        logger.info(
            "record_verified_share: evidence %s recorded but share row absent "
            "(epoch settled/purged) — treating replay as no-op",
            evidence_hash,
        )
        return RewardShare(
            miner_id=recorded.miner_id,
            chain_id=recorded.chain_id,
            epoch_number=recorded.epoch_number,
            shares=recorded.shares,
            jobs_completed=recorded.jobs_completed,
            source=recorded.source,
            evidence_tx_hash=recorded.evidence_tx_hash,
            verified=True,
            voided=True,
        )
    logger.info("record_verified_share: duplicate evidence %s — no-op", evidence_hash)
    return share


async def record_verified_share(
    session: AsyncSession,
    *,
    miner_id: str,
    chain_id: str,
    epoch_number: int,
    shares: int,
    evidence_tx_hash: str,
    jobs_completed: int = 1,
    source: str = VERIFIED_CHAIN_SOURCE,
) -> RewardShare:
    """Record verified shares for a miner in one epoch, accumulating on conflict.

    Idempotent on ``evidence_tx_hash`` (#3216): a repeated hash with an
    identical payload is a no-op returning the existing accumulator row; a
    repeated hash with a different payload raises ``ValueError``.

    Args:
        session: Database session.
        miner_id: Pool-hub miner identifier.
        chain_id: Chain the evidence lives on.
        epoch_number: Reward epoch the shares count toward.
        shares: Verified share units contributed.
        evidence_tx_hash: Hash of the sealed chain transaction proving the
            completed work. REQUIRED and non-empty — this is what separates
            a verified share from a self-reported one. Each hash may be
            consumed exactly once.
        jobs_completed: Number of verified completions represented.
        source: Evidence source tag (default ``verified_chain``).

    Returns:
        The ``RewardShare`` accumulator row for (miner, chain, epoch, source)
        — updated with this evidence's shares on a fresh hash, returned
        unchanged on an identical retry.

    Raises:
        ValueError: If ``shares``/``jobs_completed`` are negative,
            ``epoch_number`` is negative, ``evidence_tx_hash`` is not a
            ``0x``+64-hex transaction hash, or the hash was already recorded
            with a different payload — an unverifiable or conflicting share
            is refused, not stored.
    """
    if shares < 0 or jobs_completed < 0:
        raise ValueError("shares and jobs_completed must be non-negative")
    if epoch_number < 0:
        raise ValueError("epoch_number must be >= 0")
    evidence_hash = str(evidence_tx_hash).strip()
    if not _EVIDENCE_TX_HASH_RE.match(evidence_hash):
        raise ValueError(
            "evidence_tx_hash must be a 0x-prefixed 64-hex transaction hash: shares must derive from verified chain data"
        )

    last_error: IntegrityError | None = None
    for _attempt in range(_MAX_STAGE_ATTEMPTS):
        # Evidence first, shares second, one commit: the dedup row and the
        # share accumulation are atomic, so an evidence hash can never exist
        # without its shares or vice versa.
        session.add(
            RewardShareEvidence(
                evidence_tx_hash=evidence_hash,
                miner_id=miner_id,
                chain_id=chain_id,
                epoch_number=epoch_number,
                shares=shares,
                jobs_completed=jobs_completed,
                source=source,
            )
        )
        try:
            await session.flush()
        except IntegrityError as exc:
            # Duplicate evidence_tx_hash — resolve as retry (no-op) or
            # conflict (reject) against the committed row.
            await session.rollback()
            return await _resolve_duplicate_evidence(
                session,
                exc,
                evidence_hash=evidence_hash,
                miner_id=miner_id,
                chain_id=chain_id,
                epoch_number=epoch_number,
                source=source,
                shares=shares,
                jobs_completed=jobs_completed,
            )

        existing = (
            await session.execute(
                select(RewardShare).where(
                    RewardShare.miner_id == miner_id,
                    RewardShare.chain_id == chain_id,
                    RewardShare.epoch_number == epoch_number,
                    RewardShare.source == source,
                )
            )
        ).scalar_one_or_none()
        if existing is not None:
            existing.shares += shares
            existing.jobs_completed += jobs_completed
            existing.evidence_tx_hash = evidence_hash
            row = existing
        else:
            # #3221: shares are payable only while a registration exists.
            # A feed write landing after deregistration (late or replayed
            # evidence) must not mint payable rows for whoever re-registers
            # the id — born-voided rows stay as audit.
            registered = (
                await session.execute(
                    select(Miner.miner_id).where(
                        Miner.miner_id == miner_id,
                        Miner.chain_id == chain_id,
                    )
                )
            ).scalar_one_or_none()
            row = RewardShare(
                miner_id=miner_id,
                chain_id=chain_id,
                epoch_number=epoch_number,
                shares=shares,
                jobs_completed=jobs_completed,
                source=source,
                evidence_tx_hash=evidence_hash,
                verified=True,
                voided=registered is None,
            )
            session.add(row)
        try:
            await session.flush()
            await session.commit()
        except IntegrityError as exc:
            # Lost a concurrent insert race on uq_reward_share_miner_chain_
            # epoch_source — the rollback also undid the evidence row, so
            # restage both; the re-select above then accumulates onto the
            # winner's committed row.
            await session.rollback()
            last_error = exc
            continue
        return row
    if last_error is None:  # unreachable: the loop only exits via return or exhaustion
        raise RuntimeError("record_verified_share staging failed without an IntegrityError")
    raise last_error
