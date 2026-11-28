"""#3248: service-derived voting_ends must use the configured block cadence.

Was ``voting_period_blocks * 2`` seconds ("~2s block time") while bc-2 seals
~81 s blocks — a default proposal accepted votes for ~4 h against a
7,200-block (~6.8-day) sealed window the CLI signs via ``voting_ends_block``.

Pins:

- default ``voting_ends - voting_starts == voting_period_blocks *
  block_time_seconds`` (and the emergency class likewise),
- an explicit ``voting_ends`` payload is still respected,
- the wall-clock window and the sealed ``voting_ends_block`` count derive
  from the same ``voting_period_blocks`` (CLI/service parity, #770),
- ``block_time_seconds`` is env-overridable.
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from aitbc.utils.units import ait_to_units
from governance_service.config import Settings
from governance_service.services.governance_service import GovernanceService, _voting_window
from governance_service.storage import get_session


@pytest.fixture(scope="module", autouse=True)
def _cleanup_rows():
    yield
    import sqlite3

    from aitbc.constants import DATA_DIR

    db = DATA_DIR / "data" / "governance_service.db"
    con = sqlite3.connect(db)
    try:
        con.execute(
            "DELETE FROM votes WHERE proposal_id IN (SELECT proposal_id FROM proposals WHERE proposer_id = ?)", ("window-pin",)
        )
        con.execute("DELETE FROM proposals WHERE proposer_id = ?", ("window-pin",))
        con.execute("DELETE FROM governance_profiles WHERE user_id = ?", ("window-pin",))
        con.commit()
    finally:
        con.close()


class _Chain:
    def __init__(self):
        self.height = 1000

    async def get_voting_power(self, address, chain_id=None):
        return ait_to_units(Decimal("0"))

    async def get_circulating_supply(self, chain_id=None):
        return {"circulating_ait": "1000000", "height": self.height}

    async def get_block_height(self, chain_id=None):
        return self.height


@asynccontextmanager
async def _svc():
    async with get_session() as session:
        yield GovernanceService(session, blockchain_client=_Chain())  # type: ignore[arg-type]


async def _create(svc: GovernanceService, **extra):
    data = {
        "proposer_id": "window-pin",
        "title": "t",
        "description": "d",
        "proposal_type": "general",
    }
    data.update(extra)
    return await svc.create_proposal(data)


def _window_seconds(proposal) -> float:
    start = proposal.voting_starts.replace(tzinfo=UTC) if proposal.voting_starts.tzinfo is None else proposal.voting_starts
    end = proposal.voting_ends.replace(tzinfo=UTC) if proposal.voting_ends.tzinfo is None else proposal.voting_ends
    return (end - start).total_seconds()


@pytest.mark.asyncio
async def test_default_window_uses_configured_block_time() -> None:
    from governance_service.config import settings

    async with _svc() as svc:
        p = await _create(svc)
    expected = settings.voting_period_blocks * settings.block_time_seconds
    assert _window_seconds(p) == pytest.approx(expected)
    # And it is the sealed-window length, not the old 2 s assumption.
    assert expected == pytest.approx(7200 * 81.0)


@pytest.mark.asyncio
async def test_emergency_window_uses_configured_block_time() -> None:
    from governance_service.config import settings

    async with _svc() as svc:
        p = await _create(svc, proposal_type="emergency")
    expected = settings.emergency_voting_period_blocks * settings.block_time_seconds
    assert _window_seconds(p) == pytest.approx(expected)


@pytest.mark.asyncio
async def test_explicit_voting_ends_respected() -> None:
    # 8 days: inside the merged #3246 bounds — the minimum is the sealed
    # block window's wall-clock equivalent (7200 blocks x 81s = 6.75 days),
    # because voting_ends_block always seals block_height + voting_period
    # regardless of the caller's wall-clock choice. A shorter window would
    # close wall-clock voting while chain enforcement still runs.
    explicit = datetime.now(UTC) + timedelta(days=8)
    async with _svc() as svc:
        p = await _create(svc, voting_ends=explicit.replace(tzinfo=None))
    end = p.voting_ends.replace(tzinfo=UTC)
    assert abs((end - explicit).total_seconds()) < 2


@pytest.mark.asyncio
async def test_wallclock_and_sealed_windows_share_block_count() -> None:
    """#770 parity: the CLI seals height + voting_period_blocks while the
    service derives voting_ends — both must describe the same window."""
    from governance_service.config import settings

    async with _svc() as svc:
        p = await _create(svc)
    assert p.voting_ends_block is not None and p.block_height is not None
    sealed_blocks = p.voting_ends_block - p.block_height
    assert sealed_blocks == settings.voting_period_blocks
    wall_seconds = _window_seconds(p)
    assert wall_seconds == pytest.approx(sealed_blocks * settings.block_time_seconds)


def test_block_time_seconds_is_configurable() -> None:
    assert _voting_window(100) == timedelta(seconds=100 * 81.0)
    s = Settings(block_time_seconds=10.0)
    assert s.block_time_seconds == 10.0
