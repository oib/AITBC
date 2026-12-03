"""#3216 pins: ``record_verified_share`` is idempotent on ``evidence_tx_hash``.

AUDIT-POOLHUB-VERIFIED-SHARE-RETRY-DOUBLE-COUNTS-NO-EVIDENCE-IDEMPOTENCY-1:
before the ``reward_share_evidence`` table, every call added shares
unconditionally and overwrote ``reward_shares.evidence_tx_hash`` — a retried
or replayed feed call doubled a miner's payable shares. These pins cover:

- identical retry (same hash, same payload) -> shares counted once, no-op;
- fresh hash -> accumulates normally alongside earlier evidence;
- same hash + different payload (shares / miner / epoch / jobs) -> rejected;
- the payout view (``_verified_shares_by_epoch``) sees each evidence once.
"""

from __future__ import annotations

import pytest
from poolhub.clients.blockchain import PoolHubBlockchainClient
from poolhub.services.reward_shares import record_verified_share

EVIDENCE_A = "0x" + "a1" * 32
EVIDENCE_B = "0x" + "b2" * 32

# Same deterministic secp256k1 pair as the other reward tests.
SIGNER_ADDRESS = "0x1a642f0E3c3aF545E7AcBD38b07251B3990914F1"
SIGNER_KEY = "010101010101010101010101010101010101010101010101010101010101010101"


def _kwargs(evidence: str, **overrides):
    kwargs = {
        "miner_id": "miner-1",
        "chain_id": "ait-hub",
        "epoch_number": 0,
        "shares": 10,
        "evidence_tx_hash": evidence,
    }
    kwargs.update(overrides)
    return kwargs


class TestEvidenceIdempotency:
    @pytest.mark.asyncio
    async def test_repeated_evidence_is_a_noop(self, payout_session):
        """The defect: a retried feed call must not double the shares."""
        session = payout_session
        first = await record_verified_share(session, **_kwargs(EVIDENCE_A))
        second = await record_verified_share(session, **_kwargs(EVIDENCE_A))

        assert second is first
        assert second.shares == 10, "retry added shares a second time"
        assert second.jobs_completed == 1
        assert len(session.shares) == 1
        assert len(session.evidence) == 1

    @pytest.mark.asyncio
    async def test_retry_after_other_evidence_still_noops(self, payout_session):
        """Retry of evidence A after evidence B landed must not add A again."""
        session = payout_session
        await record_verified_share(session, **_kwargs(EVIDENCE_A, shares=10))
        await record_verified_share(session, **_kwargs(EVIDENCE_B, shares=5))
        replay = await record_verified_share(session, **_kwargs(EVIDENCE_A, shares=10))

        assert replay.shares == 15
        assert len(session.evidence) == 2

    @pytest.mark.asyncio
    async def test_different_evidence_accumulates(self, payout_session):
        session = payout_session
        await record_verified_share(session, **_kwargs(EVIDENCE_A, shares=10))
        row = await record_verified_share(session, **_kwargs(EVIDENCE_B, shares=5, jobs_completed=2))

        assert row.shares == 15
        assert row.jobs_completed == 3
        assert len(session.shares) == 1
        assert len(session.evidence) == 2
        # The accumulator keeps pointing at the latest evidence for audit.
        assert row.evidence_tx_hash == EVIDENCE_B

    @pytest.mark.asyncio
    async def test_same_hash_different_shares_is_rejected(self, payout_session):
        session = payout_session
        await record_verified_share(session, **_kwargs(EVIDENCE_A, shares=10))

        with pytest.raises(ValueError, match="already recorded"):
            await record_verified_share(session, **_kwargs(EVIDENCE_A, shares=11))

        assert session.shares[0].shares == 10
        assert len(session.evidence) == 1

    @pytest.mark.asyncio
    async def test_same_hash_different_miner_is_rejected(self, payout_session):
        """One sealed tx cannot be stretched across miners — fail closed."""
        session = payout_session
        await record_verified_share(session, **_kwargs(EVIDENCE_A))

        with pytest.raises(ValueError, match="already recorded"):
            await record_verified_share(session, **_kwargs(EVIDENCE_A, miner_id="miner-2"))

        assert len(session.shares) == 1
        assert session.shares[0].miner_id == "miner-1"

    @pytest.mark.asyncio
    async def test_same_hash_different_epoch_is_rejected(self, payout_session):
        session = payout_session
        await record_verified_share(session, **_kwargs(EVIDENCE_A, epoch_number=0))

        with pytest.raises(ValueError, match="already recorded"):
            await record_verified_share(session, **_kwargs(EVIDENCE_A, epoch_number=1))

    @pytest.mark.asyncio
    async def test_same_hash_different_jobs_completed_is_rejected(self, payout_session):
        session = payout_session
        await record_verified_share(session, **_kwargs(EVIDENCE_A, jobs_completed=1))

        with pytest.raises(ValueError, match="already recorded"):
            await record_verified_share(session, **_kwargs(EVIDENCE_A, jobs_completed=2))

    @pytest.mark.asyncio
    async def test_same_hash_different_source_is_rejected(self, payout_session):
        session = payout_session
        await record_verified_share(session, **_kwargs(EVIDENCE_A))

        with pytest.raises(ValueError, match="already recorded"):
            await record_verified_share(session, **_kwargs(EVIDENCE_A, source="other_source"))

    @pytest.mark.asyncio
    async def test_conflict_leaves_no_partial_write(self, payout_session):
        """A rejected conflict must not leave a second share row or evidence."""
        session = payout_session
        await record_verified_share(session, **_kwargs(EVIDENCE_A, shares=10))
        miner2_shares = len(session.shares)

        with pytest.raises(ValueError):
            await record_verified_share(session, **_kwargs(EVIDENCE_A, miner_id="miner-2", shares=99))

        assert len(session.shares) == miner2_shares == 1
        assert len(session.evidence) == 1

    @pytest.mark.asyncio
    async def test_evidence_seen_by_another_session_replays_as_noop(self, payout_session):
        """Simulate a retry arriving after the original commit: the dedup row
        is already durable, so the second call resolves through the
        IntegrityError path rather than the insert path."""
        session = payout_session
        await record_verified_share(session, **_kwargs(EVIDENCE_A, shares=10))
        # Fresh in-memory view of the same durable state.
        replay_session = type(session)()
        replay_session.shares.extend(session.shares)
        replay_session.evidence.extend(session.evidence)
        replay_session.claimed.update(session.claimed)

        row = await record_verified_share(replay_session, **_kwargs(EVIDENCE_A, shares=10))

        assert row.shares == 10
        assert len(replay_session.evidence) == 1
        assert len(replay_session.shares) == 1

    @pytest.mark.asyncio
    async def test_replay_after_share_purge_is_settled_noop(self, payout_session):
        """#3898 respin: the retention purge deletes shares+payouts but keeps
        evidence as the replay guard. A replayed feed call for a purged
        epoch must resolve as a no-op (transient, voided snapshot) — not
        RuntimeError, and it must NOT recreate the share row (that would
        make the epoch payable-by-absence = double pay)."""
        session = payout_session
        await record_verified_share(session, **_kwargs(EVIDENCE_A, shares=10))
        assert len(session.shares) == 1

        # Simulate the purge: shares+payouts gone, evidence retained.
        session.shares.clear()

        row = await record_verified_share(session, **_kwargs(EVIDENCE_A, shares=10))

        assert row.voided is True
        assert row.evidence_tx_hash == EVIDENCE_A
        # No share row recreated, no second evidence row.
        assert len(session.shares) == 0
        assert len(session.evidence) == 1

    @pytest.mark.asyncio
    async def test_conflicting_replay_after_purge_still_rejected(self, payout_session):
        """The guard still fails closed post-purge: same hash + different
        payload is a ValueError even when the share row is gone."""
        session = payout_session
        await record_verified_share(session, **_kwargs(EVIDENCE_A, shares=10))
        session.shares.clear()

        with pytest.raises(ValueError, match="already recorded"):
            await record_verified_share(session, **_kwargs(EVIDENCE_A, shares=11))

        assert len(session.shares) == 0
        assert len(session.evidence) == 1

    @pytest.mark.asyncio
    async def test_payout_view_counts_each_evidence_once(self, payout_session):
        """End-to-end shape: a retried feed call cannot inflate the payout math."""
        client = PoolHubBlockchainClient(signer_address=SIGNER_ADDRESS, signer_private_key=SIGNER_KEY)
        session = payout_session
        await record_verified_share(session, **_kwargs(EVIDENCE_A, shares=10))
        await record_verified_share(session, **_kwargs(EVIDENCE_A, shares=10))  # replay
        await record_verified_share(session, **_kwargs(EVIDENCE_B, shares=5))

        by_epoch = await client._verified_shares_by_epoch(session)

        assert by_epoch == {0: {"miner-1": 15}}
