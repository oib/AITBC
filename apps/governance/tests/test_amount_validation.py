"""#1644: stake/delegate must reject non-positive amounts.

``stake_tokens`` feeds ``staked_tokens`` → ``calculate_voting_power`` and,
downstream, ``Vote.voting_power_used`` tallies. A negative amount drove both
negative — a vote could subtract from proposal tallies. ``delegate_voting_power``
only checked ``delegator_power < amount``, so zero/negative amounts passed.
"""

from __future__ import annotations

from decimal import Decimal
from types import SimpleNamespace

import pytest

from governance_service.services.governance_service import GovernanceService


class _Chain:
    """Blockchain stub reporting a large on-chain balance (#2873 backing check).

    The chain reports raw compute units — ``ait_to_units`` keeps the stub in
    the same units production sees (#3062)."""

    async def get_voting_power(self, address, chain_id=None):
        from aitbc.utils.units import ait_to_units

        return Decimal(ait_to_units(Decimal("1000000")))


def _svc(session=None) -> GovernanceService:
    return GovernanceService(session=session or _Session(), blockchain_client=_Chain())  # type: ignore[arg-type]


class _Session:
    """Minimal AsyncSession stub: no token record exists for any address."""

    def __init__(self):
        self.added = []

    def add(self, obj):
        self.added.append(obj)

    async def commit(self):
        pass

    async def refresh(self, obj):
        pass

    async def execute(self, stmt):
        return SimpleNamespace(scalars=lambda: SimpleNamespace(first=lambda: None, all=lambda: []))


@pytest.mark.asyncio
async def test_stake_rejects_negative_amount():
    svc = GovernanceService(session=_Session())  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="positive"):
        await svc.stake_tokens("0xabc", -5, 30)


@pytest.mark.asyncio
async def test_stake_rejects_zero_amount():
    svc = GovernanceService(session=_Session())  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="positive"):
        await svc.stake_tokens("0xabc", 0, 30)


@pytest.mark.asyncio
async def test_stake_rejects_negative_lock_period():
    svc = GovernanceService(session=_Session())  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="lock_period_days"):
        await svc.stake_tokens("0xabc", 10, -1)


@pytest.mark.asyncio
async def test_delegate_rejects_negative_amount():
    svc = GovernanceService(session=_Session())  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="positive"):
        await svc.delegate_voting_power("0xabc", "0xdef", -1)


@pytest.mark.asyncio
async def test_delegate_rejects_zero_amount():
    svc = GovernanceService(session=_Session())  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="positive"):
        await svc.delegate_voting_power("0xabc", "0xdef", 0)


@pytest.mark.asyncio
async def test_stake_accepts_positive_amount():
    svc = _svc()
    stake = await svc.stake_tokens("0xabc", 10, 30)
    assert stake.amount_staked == 10
