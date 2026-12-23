"""#5123: a refused early close must not ratchet votes down.

``close_proposal`` runs ``_reverify_vote_backing`` — which rewrites every
vote's weight to min(stored, current balance) and COMMITS — before it checks
whether the voting window even allows closing. A caller who times the call
to a voter's brief low-balance moment (a payment in flight) permanently cuts
that vote to the low figure: the write is the input cap of the next pass, so
when the balance comes back the weight does not. The final close then
tallies the cut figure — a refused, side-effect-free-on-paper call decided
the proposal.

Done when: a refused close leaves votes and tally unchanged.
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import select

from aitbc.utils.units import ait_to_units
from governance_service.domain.governance import Proposal, Vote
from governance_service.services.governance_service import GovernanceService
from governance_service.storage import get_session


@pytest.fixture(scope="module", autouse=True)
def _cleanup_rows():
    yield
    import sqlite3

    from aitbc.constants import DATA_DIR

    db = DATA_DIR / "data" / "governance_service.db"
    ids = ("0xCLOSER-UNCHANGED", "0xCLOSER-E2E", "0xCLOSER-CAP", "0xCLOSER-PERSIST")
    marks = ",".join("?" for _ in ids)
    con = sqlite3.connect(db)
    try:
        con.execute(
            "DELETE FROM votes WHERE proposal_id IN (SELECT proposal_id FROM proposals WHERE proposer_id = ?)",
            ("gov-5123-pin",),
        )
        con.execute("DELETE FROM proposals WHERE proposer_id = ?", ("gov-5123-pin",))
        con.execute(f"DELETE FROM token_stakes WHERE staker_address IN ({marks})", ids)
        con.execute(f"DELETE FROM governance_tokens WHERE holder_address IN ({marks})", ids)
        con.execute(f"DELETE FROM governance_profiles WHERE user_id IN ({marks})", ids)
        con.commit()
    finally:
        con.close()


class _Chain:
    def __init__(self, balances=None, supply=None):
        self.balances = {k.lower(): Decimal(str(v)) for k, v in (balances or {}).items()}
        self.supply = supply if supply is not None else {"circulating_ait": "1000", "height": 42}
        self.height = 42

    def set_balance(self, address: str, ait) -> None:
        self.balances[address.lower()] = Decimal(str(ait))

    async def get_voting_power(self, address, chain_id=None):
        return ait_to_units(self.balances.get(str(address).lower(), Decimal("0")))

    async def get_circulating_supply(self, chain_id=None):
        return self.supply

    async def get_block_height(self, chain_id=None):
        return self.height


@asynccontextmanager
async def _svc(chain):
    async with get_session() as session:
        yield GovernanceService(session, blockchain_client=chain)  # type: ignore[arg-type]


ADDR = "0xCLOSER-VOTER"


async def _proposal_with_vote(svc: GovernanceService, tag: str) -> str:
    """circulating 1000 → quorum 300; voter backs 200 staked by 200 → weight 400.

    The early close is always refused here: yes/(yes + worst-case against)
    is 400/2000 = 20% — far under the passing threshold, so the outcome is
    mathematically reversible and the window stands.
    """
    proposal = await svc.create_proposal(
        {
            "proposer_id": "gov-5123-pin",
            "title": f"t-{tag}",
            "description": "d",
            "proposal_type": "general",
        }
    )
    # One address per test — the suite shares one DB and a second stake for
    # the same address trips the backing cap.
    addr = f"0xCLOSER-{tag.upper()}"
    await svc.stake_tokens(addr, Decimal("200"), 30)
    await svc.create_vote(
        {
            "proposal_id": proposal.proposal_id,
            "voter_id": addr,
            "voter_address": addr,
            "vote_type": "for",
            "reason": "",
        }
    )
    return proposal.proposal_id


async def _vote_row(proposal_id: str) -> Vote:
    async with get_session() as session:
        return (await session.execute(select(Vote).where(Vote.proposal_id == proposal_id))).scalars().one()


async def _proposal_row(proposal_id: str) -> Proposal:
    async with get_session() as session:
        return (await session.execute(select(Proposal).where(Proposal.proposal_id == proposal_id))).scalars().one()


async def _end_window(proposal_id: str) -> None:
    async with get_session() as session:
        proposal = (await session.execute(select(Proposal).where(Proposal.proposal_id == proposal_id))).scalars().one()
        proposal.voting_ends = datetime.now(UTC).replace(tzinfo=None) - timedelta(seconds=1)
        await session.commit()


def _status(proposal) -> str:
    return getattr(proposal.status, "value", proposal.status)


@pytest.mark.asyncio
async def test_refused_close_leaves_votes_and_tally_unchanged() -> None:
    """ATTACK (done-when): the refused close must be side-effect-free."""
    addr = "0xCLOSER-UNCHANGED"
    chain = _Chain(balances={addr: 200})
    async with _svc(chain) as svc:
        pid = await _proposal_with_vote(svc, "unchanged")
        before_vote = await _vote_row(pid)
        assert before_vote.voting_power_used == Decimal("400")

        # The voter's balance briefly drops — a payment in flight — and
        # someone calls close. It is refused: the window is open and the
        # outcome is reversible.
        chain.set_balance(addr, 5)
        with pytest.raises(ValueError):
            await svc.close_proposal(pid)

        vote = await _vote_row(pid)
        proposal = await _proposal_row(pid)
        assert vote.voting_power_used == Decimal("400"), f"refused close ratcheted the vote to {vote.voting_power_used}"
        assert proposal.yes_votes == Decimal("400"), f"refused close ratcheted the tally to {proposal.yes_votes}"


@pytest.mark.asyncio
async def test_final_close_after_balance_restored_counts_full_weight() -> None:
    """ATTACK end-to-end (the auditor's repro): low-balance refused close,
    balance restored, final close must tally the restored backing."""
    addr = "0xCLOSER-E2E"
    chain = _Chain(balances={addr: 200})
    async with _svc(chain) as svc:
        pid = await _proposal_with_vote(svc, "e2e")

        chain.set_balance(addr, 5)
        with pytest.raises(ValueError):
            await svc.close_proposal(pid)
        chain.set_balance(addr, 200)

        await _end_window(pid)
        closed = await svc.close_proposal(pid)
        assert _status(closed) == "succeeded", f"final close: {closed.status} (yes={closed.yes_votes})"


@pytest.mark.asyncio
async def test_close_at_low_balance_still_caps_weight() -> None:
    """CONTROL — the #3062 intent stands: tokens genuinely gone AT the close
    do not count. No refused close involved; the balance is low when the
        window ends and the close is real."""
    addr = "0xCLOSER-CAP"
    chain = _Chain(balances={addr: 200})
    async with _svc(chain) as svc:
        pid = await _proposal_with_vote(svc, "cap")
        chain.set_balance(addr, 5)  # power 10 — quorum 300 unreachable
        await _end_window(pid)
        closed = await svc.close_proposal(pid)
        assert _status(closed) == "defeated"
        assert closed.yes_votes < Decimal("300")


@pytest.mark.asyncio
async def test_successful_close_still_persists_reverified_tally() -> None:
    """CONTROL: when the close genuinely goes through, the re-verified
    weights ARE written — the fix must not swap 'always writes' for
    'never writes'. A second voter scenario is unnecessary here: the write
    itself is the assertion."""
    addr = "0xCLOSER-PERSIST"
    chain = _Chain(balances={addr: 200})
    async with _svc(chain) as svc:
        pid = await _proposal_with_vote(svc, "persist")
        # Balance slightly lower at close: 150 staked-backed → weight caps
        # at 2×min(200,150) = 300 — still quorum exactly, still 100% approval.
        chain.set_balance(addr, 150)
        await _end_window(pid)
        closed = await svc.close_proposal(pid)
        assert _status(closed) == "succeeded"
        vote = await _vote_row(pid)
        assert vote.voting_power_used == Decimal("300"), (
            f"successful close must persist the re-verified weight, got {vote.voting_power_used}"
        )
