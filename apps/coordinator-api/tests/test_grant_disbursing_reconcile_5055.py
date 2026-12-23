"""#5055 pins — a DISBURSING milestone must have a way to finish or release.

The disburse request reserves the milestone (APPROVED -> DISBURSING) and
submits the treasury TRANSFER. When the transfer does not seal inside the
bounded wait the request answers 504 and the reservation stays — correctly,
the tx may still land — but nothing ever looks at it again: no finish when
it seals, no release when it provably never did, and a process crash between
submit and the hash recording leaves not even the intent in evidence.

Desired behaviour (pinned here): the attempt is recorded *before* the submit
(recipient + amount, so reconciliation always knows what to look for), and a
reconcile step walks DISBURSING milestones — a sealed payout completes PAID
with the grant counters moved, a provably-absent one releases the
reservation back to APPROVED so it can be retried, and pending/unknown stay
put.
"""

from decimal import Decimal

import pytest
from sqlmodel import Session

from coordinator_api.contexts.governance.domain.grant import (
    GrantMilestone,
    GrantProposal,
    GrantStatus,
    MilestoneStatus,
)

WALLET = "0x" + "ab" * 20
TREASURY = "0x" + "cd" * 20


def _seed_disbursing(session: Session, *, with_evidence: bool = True):
    """A milestone mid-payout: DISBURSING with the headroom reserved, as the
    504 path leaves it."""
    from coordinator_api.contexts.developer.domain.developer import Developer

    from sqlmodel import select as _select

    dev = session.exec(_select(Developer).where(Developer.wallet_address == WALLET)).first()
    if dev is None:
        dev = Developer(wallet_address=WALLET, name="Grantee")
        session.add(dev)
        session.commit()
    grant = GrantProposal(
        developer_id=dev.id,
        title="Reconcile grant",
        description="desc",
        requested_amount=Decimal("100"),
        approved_amount=Decimal("100"),
        payout_reserved_amount=Decimal("40"),
        status=GrantStatus.APPROVED,
    )
    session.add(grant)
    session.commit()
    evidence = {}
    if with_evidence:
        evidence = {
            "disbursement": {
                "treasury": TREASURY,
                "recipient": WALLET,
                "amount_ait": "40",
                "tx_hash": "0x" + "11" * 32,
                "state": "submitted",
            }
        }
    milestone = GrantMilestone(
        grant_id=grant.id,
        title="M1",
        description="milestone",
        amount=Decimal("40"),
        status=MilestoneStatus.DISBURSING,
        evidence=evidence,
    )
    session.add(milestone)
    session.commit()
    # #5203: the sweep now leaves rows alone until they are clearly older than
    # a request can run. These tests model the #4382/504-path rows — minutes
    # old by construction — so age the row past the newness horizon; the
    # explicit set overrides the onupdate touch.
    from datetime import UTC, datetime, timedelta

    milestone.updated_at = datetime.now(UTC).replace(tzinfo=None) - timedelta(seconds=600)
    session.add(milestone)
    session.commit()
    return grant, milestone


class _ProbePayout:
    """Scripted reconcile probe — no chain."""

    def __init__(self, state: str, tx_hash: str | None = None):
        self._state = state
        self._hash = tx_hash

    async def reconcile_ambiguous_submit(self, **kwargs):
        return self._state, self._hash


@pytest.mark.asyncio
async def test_sealed_disbursing_completes_paid(db_session):
    """Attack pin: the transfer sealed after the request gave up waiting —
    the reconciler finishes what the request could not."""
    from coordinator_api.contexts.governance.services.grant_disbursing_reconciler import reconcile_disbursing_once

    grant, milestone = _seed_disbursing(db_session)
    sealed_hash = "0x" + "22" * 32
    counts = await reconcile_disbursing_once(db_session, _ProbePayout("sealed", sealed_hash))

    db_session.expire_all()
    fresh_m = db_session.get(GrantMilestone, milestone.id)
    assert fresh_m.status == MilestoneStatus.PAID
    assert fresh_m.evidence["disbursement"]["tx_hash"] == sealed_hash
    fresh_g = db_session.get(GrantProposal, grant.id)
    assert fresh_g.disbursed_amount == Decimal("40")
    assert fresh_g.payout_reserved_amount == Decimal("0")
    assert counts["completed"] == 1


@pytest.mark.asyncio
async def test_absent_disbursing_releases_to_approved(db_session):
    """Attack pin: the transfer provably never landed — the reservation is
    released so the milestone can be disbursed again."""
    from coordinator_api.contexts.governance.services.grant_disbursing_reconciler import reconcile_disbursing_once

    grant, milestone = _seed_disbursing(db_session)
    counts = await reconcile_disbursing_once(db_session, _ProbePayout("absent"))

    db_session.expire_all()
    fresh_m = db_session.get(GrantMilestone, milestone.id)
    assert fresh_m.status == MilestoneStatus.APPROVED
    fresh_g = db_session.get(GrantProposal, grant.id)
    assert fresh_g.payout_reserved_amount == Decimal("0")
    assert fresh_g.disbursed_amount == Decimal("0")
    assert counts["released"] == 1


@pytest.mark.asyncio
async def test_pending_and_unknown_stay_disbursing(db_session):
    """Control: a mempool-pending or unproven transfer is money that may
    still move — the reservation must survive."""
    from coordinator_api.contexts.governance.services.grant_disbursing_reconciler import reconcile_disbursing_once

    for state in ("pending", "unknown"):
        grant, milestone = _seed_disbursing(db_session)
        await reconcile_disbursing_once(db_session, _ProbePayout(state, "0x" + "33" * 32))
        db_session.expire_all()
        fresh_m = db_session.get(GrantMilestone, milestone.id)
        assert fresh_m.status == MilestoneStatus.DISBURSING, state
        fresh_g = db_session.get(GrantProposal, grant.id)
        assert fresh_g.payout_reserved_amount == Decimal("40"), state
        db_session.delete(fresh_m)
        db_session.delete(fresh_g)
        db_session.commit()


@pytest.mark.asyncio
async def test_approved_milestones_are_not_touched(db_session):
    """Control: the reconciler's candidate set is DISBURSING only."""
    from coordinator_api.contexts.governance.services.grant_disbursing_reconciler import reconcile_disbursing_once

    grant, milestone = _seed_disbursing(db_session)
    milestone.status = MilestoneStatus.APPROVED
    db_session.add(milestone)
    db_session.commit()
    counts = await reconcile_disbursing_once(db_session, _ProbePayout("sealed", "0x" + "44" * 32))
    assert counts["seen"] == 0
    db_session.expire_all()
    assert db_session.get(GrantMilestone, milestone.id).status == MilestoneStatus.APPROVED


def test_attempt_recorded_before_submit(client, db_session):
    """Attack pin: a crash between the chain submit and the response-time
    hash recording must still leave the intent in evidence — recipient and
    amount are written BEFORE the submit goes out. Verified from inside the
    submit call itself: when the treasury TRANSFER is being sent, the
    milestone already carries its payout intent."""
    # harness mirrors test_grant_disburse_payout_4171 — local imports keep
    # this pin independent of that module's fixtures
    from fastapi.testclient import TestClient  # noqa: F401
    from sqlmodel import Session  # noqa: F401

    from aitbc.auth import create_access_token
    from coordinator_api.contexts.developer.domain.developer import Developer
    from coordinator_api.contexts.governance.routers.grants import get_grant_payout_service
    from coordinator_api.main import app

    session = db_session
    assert session is not None
    dev = Developer(wallet_address=WALLET, name="Grantee2")
    session.add(dev)
    session.commit()
    grant = GrantProposal(
        developer_id=dev.id,
        title="Attempt grant",
        description="desc",
        requested_amount=Decimal("100"),
        approved_amount=Decimal("100"),
        status=GrantStatus.APPROVED,
    )
    session.add(grant)
    session.commit()
    milestone = GrantMilestone(
        grant_id=grant.id, title="M1", description="m", amount=Decimal("40"), status=MilestoneStatus.APPROVED
    )
    session.add(milestone)
    session.commit()

    seen: dict = {}

    class _ObservingPayout:
        configured = True
        treasury_address = TREASURY

        async def submit_transfer(self, **kwargs):
            # at submit time the intent must already be durable — read it fresh
            session.expire_all()
            row = session.get(GrantMilestone, milestone.id)
            seen["evidence"] = dict(row.evidence or {})
            raise RuntimeError("simulated crash mid-submit")  # process dies here — nothing after runs

        async def reconcile_ambiguous_submit(self, **kwargs):
            return "unknown", None

        async def find_submitted_transfer(self, **kwargs):
            return None

        async def wait_for_seal(self, tx_hash):
            return False

    app.dependency_overrides[get_grant_payout_service] = lambda: _ObservingPayout()
    try:
        client.post(
            f"/v1/grants/{grant.id}/disburse",
            json={"milestone_id": milestone.id},
            headers={"Authorization": f"Bearer {create_access_token('admin-a', 'admin')}"},
        )
    finally:
        app.dependency_overrides.pop(get_grant_payout_service, None)

    disbursement = (seen.get("evidence") or {}).get("disbursement") or {}
    assert disbursement.get("recipient") == WALLET, f"intent not recorded before submit: {seen.get('evidence')}"
    assert Decimal(str(disbursement.get("amount_ait"))) == Decimal("40")
