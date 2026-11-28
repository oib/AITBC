"""#3252: delegation rows must actually move voting power.

AUDIT-GOV-DELEGATION-ROWS-NEVER-READ-NO-POWER-MOVES-OVERDELEGATION-1:
``delegate_voting_power`` stored Delegation rows nothing read — the
delegate gained nothing, the delegator kept everything, and one address
could "delegate" more than it held across rows (300 of 200).

Pins for the fix:

- power MOVES: delegator keeps ``own - delegated``, delegate gains it;
- the SUM over active outgoing rows is bounded by own backing at write
  time (received delegations are not re-delegatable — no amplification);
- at read time (``_current_backed_power``, which feeds vote weight and
  close-time re-verification) outgoing is clamped proportionally when
  backing dropped, and incoming contributes ``amount * delegator_scale``
  so a delegator's backing is never counted twice;
- ``expires_at``/``is_active`` are honored.
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from aitbc.utils.units import ait_to_units
from governance_service.domain.governance import Delegation, Proposal
from governance_service.services.governance_service import GovernanceService
from governance_service.storage import get_session

ADDRS = tuple(f"0xDEL-{c}" for c in "ABCDEFGHIJKLMNT")


@pytest.fixture(scope="module", autouse=True)
def _cleanup_rows():
    yield
    import sqlite3

    from aitbc.constants import DATA_DIR

    db = DATA_DIR / "data" / "governance_service.db"
    marks = ",".join("?" for _ in ADDRS)
    con = sqlite3.connect(db)
    try:
        con.execute(
            "DELETE FROM votes WHERE proposal_id IN (SELECT proposal_id FROM proposals WHERE proposer_id = ?)",
            ("gov-delegate-pin",),
        )
        con.execute("DELETE FROM proposals WHERE proposer_id = ?", ("gov-delegate-pin",))
        con.execute(
            f"DELETE FROM delegations WHERE delegator_address IN ({marks}) OR delegate_address IN ({marks})",
            ADDRS + ADDRS,
        )
        con.execute(f"DELETE FROM token_stakes WHERE staker_address IN ({marks})", ADDRS)
        con.execute(f"DELETE FROM governance_tokens WHERE holder_address IN ({marks})", ADDRS)
        con.execute(f"DELETE FROM governance_profiles WHERE user_id IN ({marks})", ADDRS)
        con.commit()
    finally:
        con.close()


class _Chain:
    def __init__(self, balances=None, supply=None):
        self.balances = {k.lower(): Decimal(str(v)) for k, v in (balances or {}).items()}
        self.supply = supply if supply is not None else {"circulating_ait": "1000000", "height": 42}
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


async def _stake(svc: GovernanceService, address: str, amount: str, chain: _Chain) -> None:
    chain.set_balance(address, amount)
    await svc.stake_tokens(address, Decimal(amount), 30)


# ------------------------------------------------------------------ power moves


@pytest.mark.asyncio
async def test_delegate_moves_power() -> None:
    """A stakes 100 AIT backed by 100 → own power 200. Delegating 150 leaves
    A with 50 and gives B 150 — before the fix both read 200/0."""
    chain = _Chain()
    async with _svc(chain) as svc:
        await _stake(svc, "0xDEL-A", "100", chain)
        assert await svc.calculate_voting_power("0xDEL-A") == Decimal("200")

        await svc.delegate_voting_power("0xDEL-A", "0xDEL-B", Decimal("150"))

        assert await svc.calculate_voting_power("0xDEL-A") == Decimal("50")
        assert await svc.calculate_voting_power("0xDEL-B") == Decimal("150")


@pytest.mark.asyncio
async def test_overdelegation_across_rows_refused() -> None:
    """The audit repro: own 200, delegate 150 then try 100 more — the SUM
    over active rows must stay within backing (delegatable is 50)."""
    chain = _Chain()
    async with _svc(chain) as svc:
        await _stake(svc, "0xDEL-C", "100", chain)
        await svc.delegate_voting_power("0xDEL-C", "0xDEL-D", Decimal("150"))
        with pytest.raises(ValueError, match="Insufficient own backing"):
            await svc.delegate_voting_power("0xDEL-C", "0xDEL-E", Decimal("100"))
        # 50 more exactly fills the remaining delegatable budget.
        await svc.delegate_voting_power("0xDEL-C", "0xDEL-E", Decimal("50"))
        assert await svc.calculate_voting_power("0xDEL-C") == Decimal("0")
        assert await svc.calculate_voting_power("0xDEL-D") == Decimal("150")
        assert await svc.calculate_voting_power("0xDEL-E") == Decimal("50")


@pytest.mark.asyncio
async def test_received_delegation_is_not_redelegatable() -> None:
    """B holds only delegated power (own backing 0) — it cannot delegate
    what it does not own; amplification chains cannot form."""
    chain = _Chain()
    async with _svc(chain) as svc:
        await _stake(svc, "0xDEL-F", "100", chain)
        await svc.delegate_voting_power("0xDEL-F", "0xDEL-G", Decimal("150"))
        with pytest.raises(ValueError, match="Insufficient own backing"):
            await svc.delegate_voting_power("0xDEL-G", "0xDEL-H", Decimal("100"))


# ------------------------------------------------------------- read-side clamp


@pytest.mark.asyncio
async def test_backing_drop_clamps_proportionally() -> None:
    """A delegates its full 200 to B, then the wallet balance drops to 25
    AIT (backed power 50). Outgoing is clamped: A keeps 0, B receives
    200 * (50/200) = 50 — power is conserved, never invented."""
    chain = _Chain()
    async with _svc(chain) as svc:
        await _stake(svc, "0xDEL-I", "100", chain)
        await svc.delegate_voting_power("0xDEL-I", "0xDEL-J", Decimal("200"))
        assert await svc.calculate_voting_power("0xDEL-I") == Decimal("0")
        assert await svc.calculate_voting_power("0xDEL-J") == Decimal("200")

        chain.set_balance("0xDEL-I", 25)  # backed = min(100 stake, 25) * 2 = 50
        assert await svc.calculate_voting_power("0xDEL-I") == Decimal("0")
        assert await svc.calculate_voting_power("0xDEL-J") == Decimal("50")


@pytest.mark.asyncio
async def test_expired_and_inactive_delegations_give_no_power() -> None:
    """expires_at in the past and is_active=False rows move nothing."""
    chain = _Chain()
    async with _svc(chain) as svc, get_session() as session:
        await _stake(svc, "0xDEL-K", "100", chain)
        past = datetime.now(UTC).replace(tzinfo=None) - timedelta(days=1)
        session.add(
            Delegation(
                delegator_address="0xDEL-K",
                delegate_address="0xDEL-L",
                voting_power=Decimal("150"),
                expires_at=past,
                is_active=True,
            )
        )
        session.add(
            Delegation(
                delegator_address="0xDEL-K",
                delegate_address="0xDEL-M",
                voting_power=Decimal("150"),
                is_active=False,
            )
        )
        await session.commit()

        assert await svc.calculate_voting_power("0xDEL-K") == Decimal("200")
        assert await svc.calculate_voting_power("0xDEL-L") == Decimal("0")
        assert await svc.calculate_voting_power("0xDEL-M") == Decimal("0")


# ------------------------------------------------------- close-time path


@pytest.mark.asyncio
async def test_close_reverification_counts_delegated_power() -> None:
    """End-to-end: A stakes and delegates 150 to B; B (zero own backing)
    votes. At close, B's effective power is the delegated 150 — the tally
    counts it, which is the whole point of delegation."""
    from sqlalchemy import select as sa_select

    chain = _Chain(
        balances={"0xDEL-N": 100},
        supply={"circulating_ait": "100", "height": 1},  # quorum = 30
    )
    pid = None
    async with _svc(chain) as svc:
        proposal = await svc.create_proposal(
            {
                "proposer_id": "gov-delegate-pin",
                "title": "t",
                "description": "d",
                "proposal_type": "general",
            }
        )
        pid = proposal.proposal_id
        await _stake(svc, "0xDEL-N", "100", chain)
        await svc.delegate_voting_power("0xDEL-N", "0xDEL-T", Decimal("150"))
        await svc.create_vote(
            {
                "proposal_id": pid,
                "voter_id": "0xDEL-T",
                "voter_address": "0xDEL-T",
                "vote_type": "for",
                "reason": "",
            }
        )

    async with get_session() as session:
        proposal = (await session.execute(sa_select(Proposal).where(Proposal.proposal_id == pid))).scalars().one()
        proposal.voting_ends = datetime.now(UTC).replace(tzinfo=None) - timedelta(seconds=1)
        await session.commit()

    async with _svc(chain) as svc:
        closed = await svc.close_proposal(pid)

    assert str(closed.status) == "succeeded"
    # B's delegated 150 counted at close — delegator A's remaining 50 did
    # not vote, so the tally is exactly the delegated amount.
    assert closed.yes_votes == Decimal("150")
