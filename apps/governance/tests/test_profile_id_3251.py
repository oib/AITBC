"""#3251 — profile init must not lock the address out of propose/vote.

``create_profile`` generated a ``gov_<hex>`` profile_id while
``_ensure_governance_profile`` (propose/vote) keys on the actor address:
the lookup missed and the auto-profile INSERT hit the ``user_id`` unique
constraint -> IntegrityError -> 500. ``profile_id`` is now the user key
(``profile_id == user_id``), matching the auto-profile and the
``proposer_id``/``voter_id`` FKs; ``_ensure_governance_profile`` also
matches legacy ``gov_*`` rows by ``user_id`` and re-keys them.
"""

from __future__ import annotations

import sqlite3
from contextlib import asynccontextmanager
from decimal import Decimal
from typing import Any

import pytest
from eth_keys import keys

from governance_service.config import settings  # noqa: F401 — ensures env parity with suite
from governance_service.services.governance_service import GovernanceService
from governance_service.storage import get_session

PRIVKEY = "0x" + "33" * 32
ADDR = keys.PrivateKey(bytes.fromhex(PRIVKEY.removeprefix("0x"))).public_key.to_checksum_address()
LEGACY_ID = "gov_3251legacy"


class _Chain:
    async def get_voting_power(self, address, chain_id=None):
        return Decimal("0")

    async def get_circulating_supply(self, chain_id=None):
        return {"circulating_ait": "1000000", "height": 42}

    async def get_block_height(self, chain_id=None):
        return 42


@asynccontextmanager
async def _svc():
    async with get_session() as session:
        yield GovernanceService(session, blockchain_client=_Chain())  # type: ignore[arg-type]


@pytest.fixture(autouse=True)
def _cleanup_rows():
    yield
    from aitbc.constants import DATA_DIR

    db = DATA_DIR / "data" / "governance_service.db"
    con = sqlite3.connect(db)
    try:
        con.execute(
            "DELETE FROM votes WHERE proposal_id IN (SELECT proposal_id FROM proposals WHERE proposer_id = ?)",
            (ADDR,),
        )
        con.execute("DELETE FROM proposals WHERE proposer_id = ?", (ADDR,))
        con.execute("DELETE FROM governance_profiles WHERE user_id = ? OR profile_id = ?", (ADDR, LEGACY_ID))
        con.commit()
    finally:
        con.close()


async def _propose(svc: GovernanceService, proposal_id: str) -> Any:
    return await svc.create_proposal(
        {
            "proposal_id": proposal_id,
            "proposer_id": ADDR,
            "title": "t",
            "description": "d",
            "proposal_type": "general",
        }
    )


async def _vote(svc: GovernanceService, proposal_id: str) -> None:
    await svc.create_vote(
        {
            "proposal_id": proposal_id,
            "voter_id": ADDR,
            "voter_address": ADDR,
            "vote_type": "for",
            "reason": "",
        }
    )


@pytest.mark.asyncio
async def test_profile_init_then_propose_and_vote() -> None:
    """The audit repro: profile init, then propose and vote as that address."""
    async with _svc() as svc:
        profile = await svc.create_profile({"user_id": ADDR})
        assert profile.profile_id == ADDR

        proposal = await _propose(svc, "prop_3251_a")
        assert proposal.proposal_id == "prop_3251_a"

        await _vote(svc, "prop_3251_a")

        votes = await svc.list_votes(proposal_id="prop_3251_a")
        assert len(votes) == 1
        assert votes[0].voter_id == ADDR


@pytest.mark.asyncio
async def test_legacy_gov_profile_id_is_rekeyed() -> None:
    """A pre-fix profile row (profile_id=gov_*, user_id=address) must not
    500 the next propose — ensure re-keys it to the address."""
    from governance_service.domain.governance import GovernanceProfile

    async with _svc() as svc:
        legacy = GovernanceProfile(user_id=ADDR)
        legacy.profile_id = LEGACY_ID
        svc.session.add(legacy)
        await svc.session.commit()

        proposal = await _propose(svc, "prop_3251_b")
        assert proposal.proposal_id == "prop_3251_b"

        refreshed = await svc.get_profile(ADDR)
        assert refreshed is not None
        assert refreshed.profile_id == ADDR
