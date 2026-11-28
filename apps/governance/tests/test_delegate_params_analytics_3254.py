"""#3254: delegate 400-as-500, stale /params constants, always-zero /analytics.

Pins:
- ``POST /v1/governance/delegate`` maps the service ``ValueError``s (#1644
  non-positive amount, insufficient power) to 400, not 500.
- ``GET /v1/governance/params`` serves the enforced ``settings`` values —
  the hardcoded 2 June constants (604800 s period, 0.5 quorum, 1000 deposit)
  and the unenforced deposit/per-period limits are gone.
- ``GET /v1/governance/analytics`` counts real ``proposals``/``votes`` rows
  inside the requested window instead of returning zeros; an unknown period
  is a 400, not a silent mis-scope.
"""

from __future__ import annotations

import json
import sqlite3
import time
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from eth_keys import keys
from eth_utils import keccak
from fastapi.testclient import TestClient
from sqlalchemy import update

from governance_service.config import settings
from governance_service.domain.governance import (
    GovernanceProfile,
    Proposal,
    ProposalStatus,
    Vote,
    VoteType,
)
from governance_service.main import DelegateRequest, app
from governance_service.services.governance_service import GovernanceService
from governance_service.storage import get_session

PRIVKEY = "0x" + "33" * 32


def _address(privkey: str) -> str:
    return keys.PrivateKey(bytes.fromhex(privkey.removeprefix("0x"))).public_key.to_checksum_address()


def _sign(private_key: str, payload: dict[str, Any]) -> str:
    msg = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
    pk = keys.PrivateKey(bytes.fromhex(private_key.removeprefix("0x")))
    return pk.sign_msg_hash(keccak(msg)).to_hex()


def _delegate_body(amount: str) -> dict[str, Any]:
    """A DelegateRequest-signed body, signed exactly as the route verifies it."""
    delegator = _address(PRIVKEY)
    req = DelegateRequest(
        delegator_address=delegator,
        delegate_address="0x" + "44" * 20,
        amount=Decimal(amount),
        timestamp=time.time(),
    )
    unsigned = req.model_dump(mode="json")
    unsigned.pop("signature", None)
    body = dict(unsigned)
    body["signature"] = _sign(PRIVKEY, unsigned)
    return body


@pytest.fixture
def client() -> TestClient:
    return TestClient(app)


class _Chain:
    async def get_voting_power(self, address, chain_id=None):
        return Decimal("0")


# ── delegate: ValueError -> 400 ──────────────────────────────────────


def test_delegate_nonpositive_amount_is_400_not_500(client: TestClient) -> None:
    r = client.post("/v1/governance/delegate", json=_delegate_body("0"))
    assert r.status_code == 400, r.text
    assert "positive" in r.json()["error"]


def test_delegate_insufficient_power_is_400_not_500(client: TestClient) -> None:
    # Fresh address has zero stake-backed power; any positive amount fails
    # the #1644 power check — a caller error, not a server fault.
    r = client.post("/v1/governance/delegate", json=_delegate_body("5"))
    assert r.status_code == 400, r.text
    assert "Insufficient" in r.json()["error"]


# ── /params: settings-backed, no fabricated constants ────────────────


def test_params_serves_settings_values(client: TestClient) -> None:
    data = client.get("/v1/governance/params").json()
    assert data["quorum_percent"] == settings.quorum_percent
    assert data["approval_percent"] == settings.approval_percent
    assert data["voting_period_blocks"] == settings.voting_period_blocks
    assert data["timelock_blocks"] == settings.timelock_blocks
    assert data["emergency_quorum_percent"] == settings.emergency_quorum_percent
    assert data["emergency_approval_percent"] == settings.emergency_approval_percent


def test_params_drops_fabricated_constants(client: TestClient) -> None:
    data = client.get("/v1/governance/params").json()
    for stale in (
        "voting_period",  # seconds constant contradicting voting_period_blocks
        "execution_delay",
        "quorum_threshold",
        "approval_threshold",
        "min_proposal_deposit",  # never enforced anywhere
        "max_proposals_per_period",  # never enforced anywhere
        "last_updated",
    ):
        assert stale not in data, f"stale/unbacked key still served: {stale}"


# ── /analytics: real counts inside the window ────────────────────────

_PROPOSER = "gov-3254-analytics-pin"
_VOTER = "gov-3254-analytics-voter"
_OLD = datetime.now(UTC) - timedelta(days=40)  # outside monthly(30d), inside yearly


async def _seed(session) -> None:
    """Two fresh proposals (one ACTIVE, one SUCCEEDED), one 40-day-old
    SUCCEEDED proposal, and one fresh + one old vote."""
    svc = GovernanceService(session, blockchain_client=_Chain())  # type: ignore[arg-type]
    fresh_active = await svc.create_proposal(
        {"proposer_id": _PROPOSER, "title": "t", "description": "d", "proposal_type": "general"}
    )
    fresh_passed = await svc.create_proposal(
        {"proposer_id": _PROPOSER, "title": "t", "description": "d", "proposal_type": "general"}
    )
    old_passed = await svc.create_proposal(
        {"proposer_id": _PROPOSER, "title": "t", "description": "d", "proposal_type": "general"}
    )
    await session.execute(
        update(Proposal).where(Proposal.proposal_id == fresh_active.proposal_id).values(status=ProposalStatus.ACTIVE)
    )
    await session.execute(
        update(Proposal)
        .where(Proposal.proposal_id == old_passed.proposal_id)
        .values(created_at=_OLD, status=ProposalStatus.SUCCEEDED)
    )
    await session.execute(
        update(Proposal).where(Proposal.proposal_id == fresh_passed.proposal_id).values(status=ProposalStatus.SUCCEEDED)
    )
    await session.merge(GovernanceProfile(profile_id=_VOTER, user_id=_VOTER))
    for pid, created in (
        (fresh_active.proposal_id, datetime.now(UTC)),
        (old_passed.proposal_id, _OLD),
    ):
        session.add(
            Vote(
                proposal_id=pid,
                voter_id=_VOTER,
                vote_type=VoteType.FOR,
                voting_power_used=Decimal("1"),
                created_at=created,
            )
        )
    await session.commit()


@pytest.fixture(scope="module", autouse=True)
def _cleanup_seeded_rows():
    yield
    from aitbc.constants import DATA_DIR

    db = DATA_DIR / "data" / "governance_service.db"
    con = sqlite3.connect(db)
    try:
        con.execute("DELETE FROM votes WHERE voter_id = ?", (_VOTER,))
        con.execute("DELETE FROM proposals WHERE proposer_id = ?", (_PROPOSER,))
        con.execute("DELETE FROM governance_profiles WHERE user_id IN (?, ?)", (_VOTER, _PROPOSER))
        con.commit()
    finally:
        con.close()


@pytest.mark.asyncio
async def test_analytics_counts_real_rows_in_window() -> None:
    """Deltas around the seed — the suite shares one sqlite DB, so absolute
    counts are meaningless; the window semantics are what is pinned."""
    async with get_session() as session:
        svc = GovernanceService(session, blockchain_client=_Chain())  # type: ignore[arg-type]
        m0 = await svc.get_analytics("monthly")
        y0 = await svc.get_analytics("yearly")
        a0 = await svc.get_analytics("all-time")

        await _seed(session)

        m1 = await svc.get_analytics("monthly")
        y1 = await svc.get_analytics("yearly")
        a1 = await svc.get_analytics("all-time")

    # Seeded: 2 fresh proposals (ACTIVE + SUCCEEDED) + 1 proposal created
    # 40d ago (SUCCEEDED); votes: 1 fresh + 1 old. monthly(30d) sees the
    # fresh rows only; yearly/all-time see all three proposals.
    assert m1["total_proposals"] - m0["total_proposals"] == 2
    assert y1["total_proposals"] - y0["total_proposals"] == 3
    assert a1["total_proposals"] - a0["total_proposals"] == 3
    assert m1["total_votes"] - m0["total_votes"] == 1
    assert y1["total_votes"] - y0["total_votes"] == 2
    assert a1["total_votes"] - a0["total_votes"] == 2
    # Status breakdown inside the monthly window: +1 active, +1 passed.
    assert m1["active_proposals"] - m0["active_proposals"] == 1
    assert m1["passed_proposals"] - m0["passed_proposals"] == 1
    # Yearly adds the 40-day-old SUCCEEDED row to passed.
    assert y1["passed_proposals"] - y0["passed_proposals"] == 2


def test_analytics_rejects_unknown_period(client: TestClient) -> None:
    r = client.get("/v1/governance/analytics", params={"period": "fortnightly"})
    assert r.status_code == 400, r.text


def test_analytics_echoes_period_and_counts_votes(client: TestClient) -> None:
    # Route-level smoke: real DB counts, shape unchanged.
    data = client.get("/v1/governance/analytics", params={"period": "weekly"}).json()
    assert data["period"] == "weekly"
    for key in ("total_proposals", "active_proposals", "passed_proposals", "total_votes"):
        assert isinstance(data[key], int) and data[key] >= 0
