"""#3250: stake cap must count ACTIVE stakes, not lifetime staked_tokens.

Pins:

- ``stake_tokens`` caps ``active unexpired stake sum + amount`` against the
  on-chain backing — expired locks free their allowance, so an address can
  stake again once old locks lapse (the old code compared the never-
  decremented ``token_record.staked_tokens`` and locked the address out
  permanently once lifetime stakes reached its balance).
- ``lock_period_days`` must be >= 1 and bounded — 0 produced an instantly
  expired (zero-power) stake that still consumed the allowance, and a huge
  value overflowed ``timedelta`` into a 500.
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import select

from aitbc.utils.units import ait_to_units
from governance_service.domain.governance import TokenStake
from governance_service.services.governance_service import GovernanceService
from governance_service.storage import get_session


@pytest.fixture(scope="module", autouse=True)
def _cleanup_rows():
    yield
    import sqlite3

    from aitbc.constants import DATA_DIR

    db = DATA_DIR / "data" / "governance_service.db"
    ids = ("0xCAP1", "0xCAP2", "0xCAP3", "0xCAP4")
    marks = ",".join("?" for _ in ids)
    con = sqlite3.connect(db)
    try:
        con.execute(f"DELETE FROM token_stakes WHERE staker_address IN ({marks})", ids)
        con.execute(f"DELETE FROM governance_tokens WHERE holder_address IN ({marks})", ids)
        con.commit()
    finally:
        con.close()


class _Chain:
    def __init__(self, balances=None):
        self.balances = {k.lower(): Decimal(str(v)) for k, v in (balances or {}).items()}

    async def get_voting_power(self, address, chain_id=None):
        return ait_to_units(self.balances.get(str(address).lower(), Decimal("0")))

    async def get_circulating_supply(self, chain_id=None):
        return {"circulating_ait": "1000000", "height": 42}

    async def get_block_height(self, chain_id=None):
        return 42


@asynccontextmanager
async def _svc(chain):
    async with get_session() as session:
        yield GovernanceService(session, blockchain_client=chain)  # type: ignore[arg-type]


async def _expired_stake(session, address: str, amount) -> None:
    session.add(
        TokenStake(
            staker_address=address,
            amount_staked=Decimal(str(amount)),
            lock_period_days=30,
            staked_at=datetime.now(UTC).replace(tzinfo=None) - timedelta(days=60),
            unstakes_at=datetime.now(UTC).replace(tzinfo=None) - timedelta(days=30),
            is_active=True,
        )
    )
    await session.commit()


@pytest.mark.asyncio
async def test_expired_stakes_free_the_cap() -> None:
    """Lifetime staked_tokens == balance but every lock expired → can stake
    the full balance again (old code: permanent lockout)."""
    addr = "0xCAP1"
    chain = _Chain(balances={addr: 100})
    async with _svc(chain) as svc, get_session() as session:
        await _expired_stake(session, addr, 100)
        # token_record.staked_tokens is still 0 here (row inserted directly),
        # so also exercise the real path: stake 60 live, expire it manually.
        stake = await svc.stake_tokens(addr, Decimal("60"), 30)
        stake.unstakes_at = datetime.now(UTC).replace(tzinfo=None) - timedelta(seconds=1)
        await session.commit()

        # Active sum is now 0 → full 100 AIT backing is available again.
        await svc.stake_tokens(addr, Decimal("100"), 30)


@pytest.mark.asyncio
async def test_active_stakes_still_capped() -> None:
    addr = "0xCAP2"
    chain = _Chain(balances={addr: 100})
    async with _svc(chain) as svc:
        await svc.stake_tokens(addr, Decimal("60"), 30)
        with pytest.raises(ValueError, match="exceeds on-chain backing"):
            await svc.stake_tokens(addr, Decimal("50"), 30)
        await svc.stake_tokens(addr, Decimal("40"), 30)  # 60 + 40 == 100 ok


@pytest.mark.asyncio
async def test_lock_period_bounds() -> None:
    addr = "0xCAP3"
    chain = _Chain(balances={addr: 1000})
    async with _svc(chain) as svc:
        for bad in (0, -5, 3651, 10**20):
            with pytest.raises(ValueError, match="lock_period_days"):
                await svc.stake_tokens(addr, Decimal("1"), bad)
        # Boundary values still work.
        await svc.stake_tokens(addr, Decimal("1"), 1)
        await svc.stake_tokens(addr, Decimal("1"), GovernanceService._MAX_LOCK_PERIOD_DAYS)


@pytest.mark.asyncio
async def test_lifetime_counter_still_accumulates() -> None:
    """token_record.staked_tokens remains a lifetime counter (audit trail);
    only the CAP moved to the active sum."""
    addr = "0xCAP4"
    chain = _Chain(balances={addr: 100})
    async with _svc(chain) as svc, get_session() as session:
        await svc.stake_tokens(addr, Decimal("60"), 30)
        stake = (await session.execute(select(TokenStake).where(TokenStake.staker_address == addr))).scalars().one()
        stake.unstakes_at = datetime.now(UTC).replace(tzinfo=None) - timedelta(seconds=1)
        await session.commit()
        await svc.stake_tokens(addr, Decimal("40"), 30)

        from governance_service.domain.governance import GovernanceToken

        record = (await session.execute(select(GovernanceToken).where(GovernanceToken.holder_address == addr))).scalars().one()
        assert record.staked_tokens == Decimal("100")
