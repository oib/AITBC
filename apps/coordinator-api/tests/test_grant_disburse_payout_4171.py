"""#4171: POST /v1/grants/{id}/disburse wired to a treasury-signed TRANSFER.

Pins the payout leg ordering: milestone APPROVED -> DISBURSING reservation
(+ grant headroom) before submit, PAID + tx hash only after seal, released
reservation on provable submit failure, and a held DISBURSING reservation
when the tx is submitted but unsealed.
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
from coordinator_api.contexts.governance.services.grant_payout import (
    GrantPayoutError,
    GrantPayoutService,
)
from coordinator_api.main import app

BASE = "/v1/grants"
WALLET = "0x" + "ab" * 20
TREASURY = "0x" + "cd" * 20


def _admin() -> dict[str, str]:
    return {"Authorization": f"Bearer {create_access_token('admin-a', 'admin')}"}


def _seed(session: Session) -> tuple[GrantProposal, GrantMilestone]:
    dev = Developer(wallet_address=WALLET, name="Grantee")
    session.add(dev)
    session.commit()
    grant = GrantProposal(
        developer_id=dev.id,
        title="Payout grant",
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
        status=MilestoneStatus.APPROVED,
    )
    session.add(milestone)
    session.commit()
    return grant, milestone


class _FakePayout:
    """Stand-in for GrantPayoutService — no chain, scripted outcomes."""

    def __init__(self, *, configured: bool = True, seal: bool = True, submit_exc: Exception | None = None):
        self.configured = configured
        self.treasury_address = TREASURY if configured else ""
        self._seal = seal
        self._submit_exc = submit_exc
        self.submitted: list[dict[str, Any]] = []

    async def submit_transfer(self, **kwargs: Any) -> str:
        self.submitted.append(kwargs)
        if self._submit_exc is not None:
            raise self._submit_exc
        return "0x" + "11" * 32

    async def find_submitted_transfer(self, **kwargs: Any) -> str | None:
        return None

    async def wait_for_seal(self, tx_hash: str) -> bool:
        return self._seal


def _override_payout(payout: _FakePayout):
    app.dependency_overrides[get_grant_payout_service] = lambda: payout


@pytest.fixture
def payout_client(client: TestClient, db_session: Session):
    yield client, db_session
    app.dependency_overrides.pop(get_grant_payout_service, None)


@pytest.mark.unit
def test_disburse_requires_milestone_id(payout_client) -> None:
    client, session = payout_client
    grant, _ = _seed(session)
    _override_payout(_FakePayout())
    resp = client.post(f"{BASE}/{grant.id}/disburse", json={"amount": "1"}, headers=_admin())
    assert resp.status_code == 400
    assert "milestone_id" in resp.json()["detail"]


@pytest.mark.unit
def test_disburse_unconfigured_treasury_501(payout_client) -> None:
    client, session = payout_client
    grant, milestone = _seed(session)
    _override_payout(_FakePayout(configured=False))
    resp = client.post(f"{BASE}/{grant.id}/disburse", json={"milestone_id": milestone.id}, headers=_admin())
    assert resp.status_code == 501
    session.expire_all()
    assert session.get(GrantMilestone, milestone.id).status == MilestoneStatus.APPROVED


@pytest.mark.unit
def test_disburse_sealed_marks_paid_with_tx_hash(payout_client) -> None:
    client, session = payout_client
    grant, milestone = _seed(session)
    fake = _FakePayout()
    _override_payout(fake)
    resp = client.post(f"{BASE}/{grant.id}/disburse", json={"milestone_id": milestone.id}, headers=_admin())
    assert resp.status_code == 200, resp.text
    assert Decimal(resp.json()["disbursed_amount"]) == Decimal("40")
    session.expire_all()
    fresh_m = session.get(GrantMilestone, milestone.id)
    assert fresh_m.status == MilestoneStatus.PAID
    assert fresh_m.evidence["disbursement"]["tx_hash"] == "0x" + "11" * 32
    fresh_g = session.get(GrantProposal, grant.id)
    assert fresh_g.disbursed_amount == Decimal("40")
    assert fresh_g.payout_reserved_amount == Decimal("0")
    # The payout leg saw the milestone amount and the grantee wallet.
    assert fake.submitted[0]["to_address"] == WALLET
    assert fake.submitted[0]["amount_ait"] == Decimal("40")


@pytest.mark.unit
def test_disburse_submit_failure_releases_reservation(payout_client) -> None:
    client, session = payout_client
    grant, milestone = _seed(session)
    _override_payout(_FakePayout(submit_exc=GrantPayoutError("rpc down")))
    resp = client.post(f"{BASE}/{grant.id}/disburse", json={"milestone_id": milestone.id}, headers=_admin())
    assert resp.status_code == 502
    session.expire_all()
    assert session.get(GrantMilestone, milestone.id).status == MilestoneStatus.APPROVED
    assert session.get(GrantProposal, grant.id).payout_reserved_amount == Decimal("0")


@pytest.mark.unit
def test_disburse_unsealed_keeps_disbursing_reservation(payout_client) -> None:
    client, session = payout_client
    grant, milestone = _seed(session)
    _override_payout(_FakePayout(seal=False))
    resp = client.post(f"{BASE}/{grant.id}/disburse", json={"milestone_id": milestone.id}, headers=_admin())
    assert resp.status_code == 504
    assert "0x" + "11" * 32 in resp.json()["detail"]
    session.expire_all()
    fresh_m = session.get(GrantMilestone, milestone.id)
    assert fresh_m.status == MilestoneStatus.DISBURSING
    assert fresh_m.evidence["disbursement"]["tx_hash"] == "0x" + "11" * 32
    # Headroom stays reserved — the tx may still land.
    assert session.get(GrantProposal, grant.id).payout_reserved_amount == Decimal("40")


@pytest.mark.unit
def test_disburse_paid_milestone_rejected(payout_client) -> None:
    client, session = payout_client
    grant, milestone = _seed(session)
    _override_payout(_FakePayout())
    first = client.post(f"{BASE}/{grant.id}/disburse", json={"milestone_id": milestone.id}, headers=_admin())
    assert first.status_code == 200
    second = client.post(f"{BASE}/{grant.id}/disburse", json={"milestone_id": milestone.id}, headers=_admin())
    assert second.status_code == 400
    assert "already paid" in second.json()["detail"].lower()


@pytest.mark.unit
def test_claim_reserves_headroom_and_blocks_overspend(db_session: Session) -> None:
    from coordinator_api.contexts.governance.services.grant_service import GrantService

    grant, milestone = _seed(db_session)
    svc = GrantService(db_session)
    claimed_grant, claimed_m = svc.claim_milestone_for_payout(grant.id, milestone.id)
    assert claimed_m.status == MilestoneStatus.DISBURSING
    assert claimed_grant.payout_reserved_amount == Decimal("40")
    # A second milestone for 70 would exceed approved-disbursed-reserved (60).
    big = GrantMilestone(grant_id=grant.id, title="M2", description="d", amount=Decimal("70"), status=MilestoneStatus.APPROVED)
    db_session.add(big)
    db_session.commit()
    with pytest.raises(ValueError, match="approved balance"):
        svc.claim_milestone_for_payout(grant.id, big.id)
    small = GrantMilestone(
        grant_id=grant.id, title="M3", description="d", amount=Decimal("60"), status=MilestoneStatus.APPROVED
    )
    db_session.add(small)
    db_session.commit()
    svc.claim_milestone_for_payout(grant.id, small.id)
    svc.release_milestone_payout(grant.id, small.id)
    assert db_session.get(GrantMilestone, small.id).status == MilestoneStatus.APPROVED


@pytest.mark.unit
def test_payout_service_unconfigured_without_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("GRANT_TREASURY_ADDRESS", raising=False)
    monkeypatch.delenv("GRANT_TREASURY_PRIVATE_KEY", raising=False)
    svc = GrantPayoutService()
    assert svc.configured is False
