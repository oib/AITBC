"""#5122 AUDIT-BN-V35... no — AUDIT-GOV-TIMELOCK-SPENT-BEFORE-CLOSE-1 pins.

The execution timelock counts from ``voting_ends_block``, the *planned* end
height fixed at creation as ``block_height + voting_period``. Voting ends at
the wall-clock ``voting_ends`` — converted at the configured cadence. When the
fleet produces blocks faster than that cadence (bc-2: configured 81 s, real
68.5–70 s), the chain is far past the planned height when voting actually
ends, so the timelock is partly or wholly spent at the moment it was meant to
start: default-window proposals shrink to nothing, emergency proposals execute
the instant voting closes.

The fix anchors the timelock at the first chain height observed at-or-after
the wall-clock ``voting_ends`` (``voting_ended_height``) — never earlier by
construction, first-writer-wins. These pins prove, per the audit's matrix,
that an execute is refused until the full timelock has passed after the real
end of voting, for every window and block time.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from governance_service.config import settings
from governance_service.domain.base import governance_metadata
from governance_service.domain.governance import Proposal, ProposalStatus
from governance_service.services.governance_service import GovernanceService

# Creation at height 1000, planned window 7200 blocks -> voting_ends_block = 8200.
# At the configured 81 s cadence the window is 6.75 days; at the real 68.5 s the
# chain produces 7200*81/68.5 ~= 8515 blocks in that time, so the true height
# when wall-clock voting ends is ~9515, not 8200.
PROPOSAL_BLOCK = 1_000
VOTING_PERIOD = 7_200
PLANNED_END_BLOCK = PROPOSAL_BLOCK + VOTING_PERIOD  # 8200 — the planned (wrong) anchor
REAL_END_HEIGHT = 9_515  # the chain height when wall-clock voting actually ends
TIMELOCK = 1_290  # audit's default timelock
EMERGENCY_TIMELOCK = 215

SEALED = {"execution_payload": {"action": "parameter_change", "parameter": "p", "value": "v"}}


class StubBlockchain:
    """Height is mutable so a test can advance the chain."""

    def __init__(self, height: int, *, error: Exception | None = None):
        self.height = height
        self._error = error

    async def get_block_height(self, chain_id: str) -> int:
        if self._error is not None:
            raise self._error
        return self.height

    async def get_transaction(self, tx_hash: str, chain_id: str | None = None) -> dict | None:
        return {"tx_hash": tx_hash, "status": "confirmed", "block_height": None}

    async def get_sealed_governance_proposal(self, proposal_id: str, chain_id: str | None = None) -> dict | None:
        return dict(SEALED)


@pytest.fixture
async def session():
    engine = create_async_engine("sqlite+aiosqlite://")
    async with engine.begin() as conn:
        await conn.run_sync(governance_metadata.create_all)
    async with AsyncSession(engine, expire_on_commit=False) as s:
        yield s
    await engine.dispose()


@pytest.fixture(autouse=True)
def _settings(monkeypatch):
    monkeypatch.setattr(settings, "require_execution_timelock", True)
    monkeypatch.setattr(settings, "timelock_blocks", TIMELOCK)
    monkeypatch.setattr(settings, "emergency_timelock_blocks", EMERGENCY_TIMELOCK)
    monkeypatch.setattr(settings, "voting_period_blocks", VOTING_PERIOD)


def make_proposal(
    *,
    voting_ended_hours_ago: float = 4.0,
    voting_ended_height: int | None = None,
    proposal_type: str = "general",
    proposal_id: str = "prop_5122",
) -> Proposal:
    now = datetime.now(UTC)
    return Proposal(
        proposal_id=proposal_id,
        title="t",
        description="d",
        proposer_id="prof_1",
        proposal_type=proposal_type,
        status=ProposalStatus.SUCCEEDED,
        chain_id="ait-hub",
        block_height=PROPOSAL_BLOCK,
        voting_ends_block=PLANNED_END_BLOCK,
        voting_ended_height=voting_ended_height,
        # naive like the real SQLite round-trip the service runs against —
        # seeding aware datetimes would TypeError the sweep's in-Python WHERE
        # evaluation for a reason production never sees.
        voting_starts=(now - timedelta(hours=voting_ended_hours_ago + 4)).replace(tzinfo=None),
        voting_ends=(now - timedelta(hours=voting_ended_hours_ago)).replace(tzinfo=None),
    )


async def store(session: AsyncSession, proposal: Proposal) -> None:
    session.add(proposal)
    await session.commit()


def service(session: AsyncSession, chain: StubBlockchain) -> GovernanceService:
    return GovernanceService(session=session, blockchain_client=chain)  # type: ignore[arg-type]


class TestTimelockCountsFromRealEnd:
    """The audit's defect rows: at fast block times the planned anchor lets an
    execute through the moment voting ends. The real anchor refuses it."""

    @pytest.mark.asyncio
    async def test_refused_at_real_voting_end(self, session):
        """Default window at 68.5 s: pre-fix, 1315 of 1290 blocks were already
        spent when voting ended — execution passed. Post-fix: zero have passed."""
        chain = StubBlockchain(height=REAL_END_HEIGHT)
        proposal = make_proposal(voting_ended_height=REAL_END_HEIGHT)
        await store(session, proposal)
        with pytest.raises(ValueError, match="[Tt]imelock"):
            await service(session, chain)._enforce_execution_timelock(proposal)

    @pytest.mark.asyncio
    async def test_refused_one_block_short(self, session):
        chain = StubBlockchain(height=REAL_END_HEIGHT + TIMELOCK - 1)
        proposal = make_proposal(voting_ended_height=REAL_END_HEIGHT)
        await store(session, proposal)
        with pytest.raises(ValueError, match="[Tt]imelock"):
            await service(session, chain)._enforce_execution_timelock(proposal)

    @pytest.mark.asyncio
    async def test_passes_exactly_at_full_timelock(self, session):
        """Control: once the full timelock has elapsed *after the real end*,
        the guard does not refuse."""
        chain = StubBlockchain(height=REAL_END_HEIGHT + TIMELOCK)
        proposal = make_proposal(voting_ended_height=REAL_END_HEIGHT)
        await store(session, proposal)
        await service(session, chain)._enforce_execution_timelock(proposal)

    @pytest.mark.asyncio
    async def test_defect_height_is_refused(self, session):
        """The exact defect height: planned anchor + timelock = 9490 — pre-fix
        the timelock 'expired' there, 25 real blocks *before* voting even ended.
        Post-fix that height means nothing; refusal holds."""
        chain = StubBlockchain(height=PLANNED_END_BLOCK + TIMELOCK)
        proposal = make_proposal(voting_ended_height=REAL_END_HEIGHT)
        await store(session, proposal)
        with pytest.raises(ValueError, match="[Tt]imelock"):
            await service(session, chain)._enforce_execution_timelock(proposal)

    @pytest.mark.asyncio
    async def test_emergency_window_same_shape(self, session):
        """Emergency proposals at 70 s blocks executed instantly per the audit.
        Same anchor, shorter timelock, same invariant."""
        chain = StubBlockchain(height=REAL_END_HEIGHT + EMERGENCY_TIMELOCK - 1)
        proposal = make_proposal(voting_ended_height=REAL_END_HEIGHT, proposal_type="emergency")
        await store(session, proposal)
        with pytest.raises(ValueError, match="[Tt]imelock"):
            await service(session, chain)._enforce_execution_timelock(proposal)
        chain.height = REAL_END_HEIGHT + EMERGENCY_TIMELOCK
        await service(session, chain)._enforce_execution_timelock(proposal)


class TestAnchorSelfHealing:
    """No stamp yet — enforcement anchors at first observation past voting end,
    refuses that pass, and never anchors early."""

    @pytest.mark.asyncio
    async def test_missing_anchor_stamps_current_height_and_refuses(self, session):
        chain = StubBlockchain(height=REAL_END_HEIGHT + 50)
        proposal = make_proposal(voting_ended_height=None)
        await store(session, proposal)
        with pytest.raises(ValueError, match="[Tt]imelock"):
            await service(session, chain)._enforce_execution_timelock(proposal)
        await session.refresh(proposal)
        assert proposal.voting_ended_height == REAL_END_HEIGHT + 50

    @pytest.mark.asyncio
    async def test_self_healed_anchor_counts_correctly(self, session):
        chain = StubBlockchain(height=REAL_END_HEIGHT + 50)
        proposal = make_proposal(voting_ended_height=None)
        await store(session, proposal)
        with pytest.raises(ValueError):
            await service(session, chain)._enforce_execution_timelock(proposal)
        # advance the chain one short of the full timelock — still refused
        chain.height = REAL_END_HEIGHT + 50 + TIMELOCK - 1
        with pytest.raises(ValueError, match="[Tt]imelock"):
            await service(session, chain)._enforce_execution_timelock(proposal)
        # full timelock after the self-healed anchor — passes
        chain.height = REAL_END_HEIGHT + 50 + TIMELOCK
        await service(session, chain)._enforce_execution_timelock(proposal)

    @pytest.mark.asyncio
    async def test_voting_not_ended_refuses_without_stamping(self, session):
        """Early-close path: execution attempted before wall-clock voting_ends.
        Refused, and critically NO anchor is written — anchoring now would
        start the clock before voting ended."""
        chain = StubBlockchain(height=REAL_END_HEIGHT + TIMELOCK + 9999)
        proposal = make_proposal(voting_ended_hours_ago=-1.0, voting_ended_height=None)  # ends 1h in the future
        await store(session, proposal)
        with pytest.raises(ValueError, match="[Tt]imelock"):
            await service(session, chain)._enforce_execution_timelock(proposal)
        await session.refresh(proposal)
        assert proposal.voting_ended_height is None

    @pytest.mark.asyncio
    async def test_chain_unreachable_during_anchor_write_refuses(self, session):
        chain = StubBlockchain(height=0, error=ConnectionError("down"))
        proposal = make_proposal(voting_ended_height=None)
        await store(session, proposal)
        with pytest.raises(ValueError, match="unreachable"):
            await service(session, chain)._enforce_execution_timelock(proposal)
        await session.refresh(proposal)
        assert proposal.voting_ended_height is None


class TestFirstWriterWins:
    @pytest.mark.asyncio
    async def test_existing_anchor_is_never_overwritten(self, session):
        """The earliest observation is the most conservative correct one; a
        later pass must not move the anchor forward and shorten the delay."""
        chain = StubBlockchain(height=REAL_END_HEIGHT + 500)
        proposal = make_proposal(voting_ended_height=REAL_END_HEIGHT + 10)
        await store(session, proposal)
        with pytest.raises(ValueError, match="[Tt]imelock"):
            await service(session, chain)._enforce_execution_timelock(proposal)
        await session.refresh(proposal)
        assert proposal.voting_ended_height == REAL_END_HEIGHT + 10


class TestV2318RefusalsUnchanged:
    """Controls: the fail-closed refusals from V23-18 still hold."""

    @pytest.mark.asyncio
    async def test_missing_block_height_refused(self, session):
        chain = StubBlockchain(height=10**9)
        proposal = make_proposal(voting_ended_height=REAL_END_HEIGHT)
        proposal.block_height = None
        await store(session, proposal)
        with pytest.raises(ValueError, match="block"):
            await service(session, chain)._enforce_execution_timelock(proposal)

    @pytest.mark.asyncio
    async def test_missing_voting_ends_block_refused(self, session):
        chain = StubBlockchain(height=10**9)
        proposal = make_proposal(voting_ended_height=REAL_END_HEIGHT)
        proposal.voting_ends_block = None
        await store(session, proposal)
        with pytest.raises(ValueError, match="voting_ends_block"):
            await service(session, chain)._enforce_execution_timelock(proposal)

    @pytest.mark.asyncio
    async def test_unreachable_chain_refused(self, session):
        chain = StubBlockchain(height=0, error=ConnectionError("down"))
        proposal = make_proposal(voting_ended_height=REAL_END_HEIGHT)
        await store(session, proposal)
        with pytest.raises(ValueError, match="unreachable"):
            await service(session, chain)._enforce_execution_timelock(proposal)


class TestCloseProposalStamps:
    """close_proposal at-or-after voting end is an observation of the real end —
    it stamps the anchor so execution need not restart the full delay."""

    @pytest.mark.asyncio
    async def test_close_after_voting_end_stamps_height(self, session):
        chain = StubBlockchain(height=REAL_END_HEIGHT + 5)
        proposal = make_proposal(voting_ended_height=None, voting_ended_hours_ago=1.0)
        # quorum zero + no votes -> defeated; the close still runs its stamping pass
        proposal.quorum_required = 0
        proposal.status = ProposalStatus.ACTIVE
        await store(session, proposal)
        svc = service(session, chain)
        await svc.close_proposal(proposal.proposal_id)
        await session.refresh(proposal)
        assert proposal.voting_ended_height == REAL_END_HEIGHT + 5

    @pytest.mark.asyncio
    async def test_close_preserves_existing_stamp(self, session):
        chain = StubBlockchain(height=REAL_END_HEIGHT + 500)
        proposal = make_proposal(voting_ended_height=REAL_END_HEIGHT + 5, voting_ended_hours_ago=1.0)
        proposal.quorum_required = 0
        proposal.status = ProposalStatus.ACTIVE
        await store(session, proposal)
        svc = service(session, chain)
        await svc.close_proposal(proposal.proposal_id)
        await session.refresh(proposal)
        assert proposal.voting_ended_height == REAL_END_HEIGHT + 5

    @pytest.mark.asyncio
    async def test_close_before_voting_end_never_stamps(self, session):
        """The irreversible early close: voting has NOT ended, so anchoring now
        would start the timelock before the moment it protects."""
        chain = StubBlockchain(height=REAL_END_HEIGHT)
        proposal = make_proposal(voting_ended_height=None, voting_ended_hours_ago=-1.0)  # ends in 1h
        proposal.quorum_required = 0
        proposal.status = ProposalStatus.ACTIVE
        await store(session, proposal)
        svc = service(session, chain)
        # early close requires mathematical irreversibility; with zero decisive
        # votes that check refuses, so expect ValueError — but the stamp check is
        # what matters: no stamp either way.
        try:
            await svc.close_proposal(proposal.proposal_id)
        except ValueError:
            pass
        await session.refresh(proposal)
        assert proposal.voting_ended_height is None


class TestSweepStamps:
    """The expiry sweep is the earliest regular observation past voting end —
    it stamps best-effort per chain, and the relabel never waits on the chain."""

    @pytest.mark.asyncio
    async def test_sweep_stamps_expired_rows(self, session):
        chain = StubBlockchain(height=REAL_END_HEIGHT + 2)
        proposal = make_proposal(voting_ended_height=None, voting_ended_hours_ago=1.0)
        proposal.status = ProposalStatus.ACTIVE
        await store(session, proposal)
        svc = service(session, chain)
        expired = await svc.expire_stale_proposals()
        assert expired >= 1
        await session.refresh(proposal)
        assert proposal.voting_ended_height == REAL_END_HEIGHT + 2
        assert str(proposal.status) == "expired"

    @pytest.mark.asyncio
    async def test_sweep_chain_down_expires_without_stamp(self, session):
        """Chain unreachable: rows still expire, the stamp waits — never the
        other way round."""
        chain = StubBlockchain(height=0, error=ConnectionError("down"))
        proposal = make_proposal(voting_ended_height=None, voting_ended_hours_ago=1.0)
        proposal.status = ProposalStatus.ACTIVE
        await store(session, proposal)
        svc = service(session, chain)
        expired = await svc.expire_stale_proposals()
        assert expired >= 1
        await session.refresh(proposal)
        assert proposal.voting_ended_height is None
        assert str(proposal.status) == "expired"

    @pytest.mark.asyncio
    async def test_sweep_does_not_touch_future_rows(self, session):
        chain = StubBlockchain(height=REAL_END_HEIGHT)
        proposal = make_proposal(voting_ended_height=None, voting_ended_hours_ago=-2.0)  # ends in 2h
        proposal.status = ProposalStatus.ACTIVE
        await store(session, proposal)
        svc = service(session, chain)
        await svc.expire_stale_proposals()
        await session.refresh(proposal)
        assert proposal.voting_ended_height is None
        assert str(proposal.status) == "active"
