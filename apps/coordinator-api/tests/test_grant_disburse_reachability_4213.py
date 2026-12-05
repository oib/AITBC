"""#4213: grant disburse reachability — the two wiring gaps.

Gap 1: ``create_grant`` stores the applicant's auth ``sub`` (a ``users.id``)
in ``developer_id``, but ``disburse`` looked up ``Developer`` by primary
key — a ``uuid4().hex`` generated independently at wallet registration —
so every real grant 400'd "Grantee has no registered wallet address".
The route now resolves users -> wallets -> developer by wallet address.

Gap 2: milestones are created PENDING and ``claim_milestone_for_payout``
requires APPROVED, but no transition existed. ``POST .../approve`` (admin)
now CASes PENDING/IN_PROGRESS/SUBMITTED -> APPROVED.
"""

from __future__ import annotations

from decimal import Decimal
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session

from aitbc.auth import create_access_token
from coordinator_api.contexts.developer.domain.developer import Developer
from coordinator_api.contexts.governance.domain.grant import (
    GrantMilestone,
    GrantProposal,
    GrantStatus,
    MilestoneStatus,
)
from coordinator_api.contexts.governance.routers.grants import get_grant_payout_service
from coordinator_api.contexts.infrastructure.domain.user import User, Wallet
from coordinator_api.main import app

BASE = "/v1/grants"
WALLET = "0x" + "ab" * 20
TREASURY = "0x" + "cd" * 20
USER_ID = "3f6c1f9e-2b7a-4c1d-9e5f-0a1b2c3d4e5f"  # dashed UUID like auth sub


def _admin() -> dict[str, str]:
    return {"Authorization": f"Bearer {create_access_token('admin-a', 'admin')}"}


class _FakePayout:
    def __init__(self) -> None:
        self.configured = True
        self.treasury_address = TREASURY
        self.submitted: list[dict[str, Any]] = []

    async def submit_transfer(self, **kwargs: Any) -> str:
        self.submitted.append(kwargs)
        return "0x" + "11" * 32

    async def find_submitted_transfer(self, **kwargs: Any) -> str | None:
        return None

    async def wait_for_seal(self, tx_hash: str) -> bool:
        return True


@pytest.fixture
def payout_client(client: TestClient, db_session: Session):
    payout = _FakePayout()
    app.dependency_overrides[get_grant_payout_service] = lambda: payout
    yield client, db_session, payout
    app.dependency_overrides.pop(get_grant_payout_service, None)


def _seed_user_grant(session: Session, *, milestone_status: MilestoneStatus = MilestoneStatus.PENDING):
    """The production shape: grant.developer_id is a users.id, the
    Developer row keys on wallet_address, linked via the Wallet table."""
    session.add(User(id=USER_ID, email="dev@example.com", username="dev-user"))
    session.add(Wallet(user_id=USER_ID, address=WALLET))
    dev = Developer(wallet_address=WALLET, name="Grantee")
    session.add(dev)
    session.commit()
    grant = GrantProposal(
        developer_id=USER_ID,
        title="User grant",
        description="desc",
        requested_amount=Decimal("100"),
        approved_amount=Decimal("100"),
        status=GrantStatus.APPROVED,
    )
    session.add(grant)
    session.commit()
    milestone = GrantMilestone(
        grant_id=grant.id,
        title="M1",
        description="milestone",
        amount=Decimal("40"),
        status=milestone_status,
    )
    session.add(milestone)
    session.commit()
    return grant, milestone


def test_disburse_resolves_grantee_via_user_wallet_link(payout_client) -> None:
    """Gap 1: a grant whose developer_id is a users.id must still find the
    registered Developer through the applicant's wallet — and pay it."""
    client, session, payout = payout_client
    grant, milestone = _seed_user_grant(session, milestone_status=MilestoneStatus.APPROVED)

    resp = client.post(f"{BASE}/{grant.id}/disburse", json={"milestone_id": milestone.id}, headers=_admin())

    assert resp.status_code == 200, resp.text
    assert payout.submitted[0]["to_address"] == WALLET
    session.refresh(milestone)
    assert milestone.status == MilestoneStatus.PAID


def test_disburse_without_wallet_link_still_400(payout_client) -> None:
    """No user->wallet->developer chain means genuinely no registered
    wallet — the 400 stays, it just stops firing on every real grant."""
    client, session, _ = payout_client
    grant = GrantProposal(
        developer_id="no-such-user",
        title="Orphan grant",
        description="desc",
        requested_amount=Decimal("10"),
        approved_amount=Decimal("10"),
        status=GrantStatus.APPROVED,
    )
    session.add(grant)
    session.commit()
    milestone = GrantMilestone(
        grant_id=grant.id, title="M", description="d", amount=Decimal("5"), status=MilestoneStatus.APPROVED
    )
    session.add(milestone)
    session.commit()

    resp = client.post(f"{BASE}/{grant.id}/disburse", json={"milestone_id": milestone.id}, headers=_admin())

    assert resp.status_code == 400
    assert "no registered wallet" in resp.json()["detail"]


def test_approve_milestone_pending_to_approved_then_disburse(payout_client) -> None:
    """Gap 2 end-to-end: PENDING milestone -> admin approve -> disburse
    reaches PAID. Before the fix the approve step did not exist and
    disburse 400'd 'Milestone is not approved for disbursement'."""
    client, session, payout = payout_client
    grant, milestone = _seed_user_grant(session)
    assert milestone.status == MilestoneStatus.PENDING

    approve = client.post(f"{BASE}/{grant.id}/milestones/{milestone.id}/approve", headers=_admin())
    assert approve.status_code == 200, approve.text
    assert approve.json()["status"] == "approved"

    resp = client.post(f"{BASE}/{grant.id}/disburse", json={"milestone_id": milestone.id}, headers=_admin())
    assert resp.status_code == 200, resp.text
    assert payout.submitted[0]["to_address"] == WALLET


def test_approve_milestone_terminal_state_rejected(payout_client) -> None:
    client, session, _ = payout_client
    grant, milestone = _seed_user_grant(session, milestone_status=MilestoneStatus.PAID)

    resp = client.post(f"{BASE}/{grant.id}/milestones/{milestone.id}/approve", headers=_admin())

    assert resp.status_code == 400
    assert "already paid or disbursing" in resp.json()["detail"]


def test_approve_milestone_wrong_grant_404s_as_400(payout_client) -> None:
    client, session, _ = payout_client
    grant, milestone = _seed_user_grant(session)
    other = GrantProposal(
        developer_id=USER_ID,
        title="Other",
        description="d",
        requested_amount=Decimal("1"),
        approved_amount=Decimal("1"),
        status=GrantStatus.APPROVED,
    )
    session.add(other)
    session.commit()

    resp = client.post(f"{BASE}/{other.id}/milestones/{milestone.id}/approve", headers=_admin())

    assert resp.status_code == 400
    assert "Milestone not found" in resp.json()["detail"]
