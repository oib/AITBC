"""#5215 — a grant payout whose submit times out must never fall back to
APPROVED on one immediate look.

The disburse request sends the transfer and waits 10s. Without an answer
it probed chain + mempool ONCE, straight away, and treated a clean absence
as proof the submit never landed: milestone back to APPROVED, operator
disburses again — but the node may still be writing the first transfer to
its mempool (up to 30s on SQLite), so both transfers end up valid and the
applicant is paid twice. The auditor reproduced it exactly: first request
502/approved, second request 504, two transfers waiting at nonces 7 and 8.

The fix: after an ambiguous submit the milestone STAYS DISBURSING no
matter what the immediate probes say — an immediate absence is not proof,
it is just the mempool-write window. The #5055 sweep (gated by #5203's
min-age, 180s >> the write window) owns the release-or-complete decision
once the transfer has had time to show up. The bond-slash lane already
works exactly this way.

Pin matrix:
- P1  ambiguous submit + clean-absent probes: the milestone stays
  DISBURSING with its headroom reserved — never released inline (the
  auditor's exact attack row)
- P2  the retried disburse is refused while the first is unresolved —
  no second transfer is ever submitted (the double-pay pin)
- P3  end-to-end "accepted after the look" (the audit's wanted test):
  the late-landing transfer is found by the sweep and completes PAID —
  exactly one payout, no double-pay
- P4  control: a definite pre-send failure (GrantPayoutError) still
  releases immediately — nothing was ever sent, no wait is owed
- P5  control: the sealed probe still recovers inline to PAID
- P6  control: a pending probe keeps the reservation (unchanged #4382)
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session, select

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
    GrantPayoutAmbiguousSubmit,
    GrantPayoutError,
)
from coordinator_api.main import app

BASE = "/v1/grants"
WALLET = "0x" + "ab" * 20
TREASURY = "0x" + "cd" * 20


def _admin() -> dict[str, str]:
    return {"Authorization": f"Bearer {create_access_token('admin-a', 'admin')}"}


def _seed(session: Session) -> tuple[GrantProposal, GrantMilestone]:
    dev = session.exec(select(Developer).where(Developer.wallet_address == WALLET)).first()
    if dev is None:
        dev = Developer(wallet_address=WALLET, name="Grantee")
        session.add(dev)
        session.commit()
    grant = GrantProposal(
        developer_id=dev.id,
        title="Late-submit grant",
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


class _LatePayout:
    """Scripted payout: the submit times out post-send; the probe verdict is
    scripted per call so 'accepted after the look' is exactly reproducible."""

    def __init__(self, probe_script: list[tuple[str, str | None]] | None = None, submit_exc: Exception | None = None):
        self.configured = True
        self.treasury_address = TREASURY
        self._probe_script = list(probe_script or [])
        self._default_probe: tuple[str, str | None] = ("absent", None)
        self._submit_exc = submit_exc if submit_exc is not None else GrantPayoutAmbiguousSubmit("timeout after send")
        self.submitted: list[dict[str, Any]] = []

    async def submit_transfer(self, **kwargs: Any) -> str:
        self.submitted.append(kwargs)
        raise self._submit_exc

    async def reconcile_ambiguous_submit(self, **kwargs: Any) -> tuple[str, str | None]:
        if self._probe_script:
            return self._probe_script.pop(0)
        return self._default_probe

    async def wait_for_seal(self, tx_hash: str) -> bool:
        # A recovered-sealed hash is sealed by definition — the inline path's
        # confirmation wait must agree with the probe verdict it follows.
        return True


@pytest.fixture
def payout_client(client: TestClient, db_session: Session):
    yield client, db_session
    app.dependency_overrides.pop(get_grant_payout_service, None)


def _override(payout: _LatePayout) -> None:
    app.dependency_overrides[get_grant_payout_service] = lambda: payout


# --- P1: the audit's attack row — absent probes, stays DISBURSING -----------


@pytest.mark.unit
def test_p1_absent_probe_after_timeout_keeps_disbursing(payout_client) -> None:
    client, session = payout_client
    grant, milestone = _seed(session)
    _override(_LatePayout())  # default probe: clean absent, straight away
    resp = client.post(f"{BASE}/{grant.id}/disburse", json={"milestone_id": milestone.id}, headers=_admin())
    session.expire_all()
    fresh_m = session.get(GrantMilestone, milestone.id)
    fresh_g = session.get(GrantProposal, grant.id)
    print("status", resp.status_code, "milestone", fresh_m.status, "reserved", fresh_g.payout_reserved_amount)
    assert resp.status_code != 502
    assert fresh_m.status == MilestoneStatus.DISBURSING
    assert fresh_g.payout_reserved_amount == Decimal("40")


# --- P2: the double-pay pin — a retry while unresolved submits nothing -------


@pytest.mark.unit
def test_p2_retry_while_unresolved_never_submits_twice(payout_client) -> None:
    client, session = payout_client
    grant, milestone = _seed(session)
    payout = _LatePayout()
    _override(payout)
    first = client.post(f"{BASE}/{grant.id}/disburse", json={"milestone_id": milestone.id}, headers=_admin())
    second = client.post(f"{BASE}/{grant.id}/disburse", json={"milestone_id": milestone.id}, headers=_admin())
    print("first", first.status_code, "second", second.status_code, "submits", len(payout.submitted))
    assert len(payout.submitted) == 1
    assert second.status_code in (400, 409)


# --- P3: accepted after the look — the sweep completes exactly one payout ----


@pytest.mark.unit
@pytest.mark.asyncio
async def test_p3_late_landing_transfer_completed_by_the_sweep(payout_client) -> None:
    client, session = payout_client
    grant, milestone = _seed(session)
    # The probes script the audit's repro exactly: absent at the immediate
    # inline look, then the node accepts the timed-out transfer — the sweep's
    # later probe finds it sealed.
    payout = _LatePayout(probe_script=[("absent", None), ("sealed", "0x" + "11" * 32)])
    _override(payout)
    resp = client.post(f"{BASE}/{grant.id}/disburse", json={"milestone_id": milestone.id}, headers=_admin())
    assert resp.status_code != 502
    session.expire_all()
    # Age the row past the sweep's newness horizon — the transfer has had its time.
    row = session.get(GrantMilestone, milestone.id)
    row.updated_at = datetime.now(UTC).replace(tzinfo=None) - timedelta(seconds=400)
    session.add(row)
    session.commit()

    from coordinator_api.contexts.governance.services.grant_disbursing_reconciler import reconcile_one

    outcome = await reconcile_one(session, payout, session.get(GrantMilestone, milestone.id))
    session.expire_all()
    fresh_m = session.get(GrantMilestone, milestone.id)
    print("sweep outcome", outcome, "milestone", fresh_m.status)
    assert outcome == "completed"
    assert fresh_m.status == MilestoneStatus.PAID
    assert len(payout.submitted) == 1  # exactly one transfer ever existed


# --- P4-P6: controls ----------------------------------------------------------


@pytest.mark.unit
def test_p4_control_definite_failure_still_releases(payout_client) -> None:
    client, session = payout_client
    grant, milestone = _seed(session)
    _override(_LatePayout(submit_exc=GrantPayoutError("recipient address invalid")))
    resp = client.post(f"{BASE}/{grant.id}/disburse", json={"milestone_id": milestone.id}, headers=_admin())
    session.expire_all()
    print("status", resp.status_code)
    assert resp.status_code == 502
    assert session.get(GrantMilestone, milestone.id).status == MilestoneStatus.APPROVED


@pytest.mark.unit
def test_p5_control_sealed_probe_recovers_inline(payout_client) -> None:
    client, session = payout_client
    grant, milestone = _seed(session)
    _override(_LatePayout(probe_script=[("sealed", "0x" + "11" * 32)]))
    resp = client.post(f"{BASE}/{grant.id}/disburse", json={"milestone_id": milestone.id}, headers=_admin())
    session.expire_all()
    print("status", resp.status_code)
    assert resp.status_code == 200
    assert session.get(GrantMilestone, milestone.id).status == MilestoneStatus.PAID


@pytest.mark.unit
def test_p6_control_pending_probe_keeps_reservation(payout_client) -> None:
    client, session = payout_client
    grant, milestone = _seed(session)
    _override(_LatePayout(probe_script=[("pending", "0x" + "22" * 32)]))
    resp = client.post(f"{BASE}/{grant.id}/disburse", json={"milestone_id": milestone.id}, headers=_admin())
    session.expire_all()
    fresh_m = session.get(GrantMilestone, milestone.id)
    print("status", resp.status_code, "milestone", fresh_m.status)
    assert resp.status_code == 504
    assert fresh_m.status == MilestoneStatus.DISBURSING
