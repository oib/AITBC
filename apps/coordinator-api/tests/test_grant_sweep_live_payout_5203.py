"""#5203 pins — the grant sweep must not free a payout that is still under way.

1. Newness: a milestone whose DISBURSING reservation is younger than a
   request can run must be left alone — the request reserves first and sends
   the transfer afterwards, so a sweep in between provably finds nothing,
   and releasing reproduces the audit's double payment exactly (first
   request 409, milestone approved, second request 200 — two transfers).

2. Ordering: the sealed lookup runs before the mempool lookup, so a transfer
   confirmed between them is in neither answer. The mempool probe must run
   first — at that earlier moment a not-yet-confirmed transfer is still
   visibly pooled — and a both-absent result must re-confirm the sealed
   probe before absence is concluded.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from coordinator_api.contexts.governance.domain.grant import GrantMilestone, GrantProposal, GrantStatus, MilestoneStatus
from sqlmodel import Session
from coordinator_api.contexts.governance.services.grant_payout import GrantPayoutService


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
    return grant, milestone


class _ProbePayout:
    """Scripted reconcile probe — no chain."""

    def __init__(self, state: str, tx_hash: str | None = None):
        self._state = state
        self._hash = tx_hash

    async def reconcile_ambiguous_submit(self, **kwargs):
        return self._state, self._hash


@pytest.mark.asyncio
async def test_fresh_disbursing_is_left_alone(db_session):
    """Attack pin 1 — the audit's first repro row: the sweep runs before the
    transfer is even sent. The milestone is seconds old; nothing is on chain
    or pooled yet. It must NOT be released."""
    from coordinator_api.contexts.governance.services.grant_disbursing_reconciler import reconcile_disbursing_once

    grant, milestone = _seed_disbursing(db_session)
    # the seed commits just now — the reservation is as fresh as an in-flight request's
    counts = await reconcile_disbursing_once(db_session, _ProbePayout("absent"))
    db_session.expire_all()
    fresh = db_session.get(GrantMilestone, milestone.id)
    assert fresh.status == MilestoneStatus.DISBURSING, (
        f"the sweep freed a payout that could still be under way: {fresh.status}"
    )
    assert counts["released"] == 0


@pytest.mark.asyncio
async def test_aged_absent_still_releases_control(db_session):
    """Control: a reservation clearly older than any request can run, with
    the probes answering cleanly-absent, still releases — the reconciler's
    purpose is intact."""
    from coordinator_api.contexts.governance.services.grant_disbursing_reconciler import reconcile_disbursing_once

    grant, milestone = _seed_disbursing(db_session)
    milestone.updated_at = datetime.now(UTC).replace(tzinfo=None) - timedelta(hours=2)
    db_session.add(milestone)
    db_session.commit()
    counts = await reconcile_disbursing_once(db_session, _ProbePayout("absent"))
    db_session.expire_all()
    aged = db_session.get(GrantMilestone, milestone.id)
    assert aged.status == MilestoneStatus.APPROVED, f"the provably-dead payout did not release: {aged.status}"
    assert counts["released"] == 1


@pytest.mark.asyncio
async def test_confirm_between_the_lookups_is_found(monkeypatch):
    """Attack pin 2 — the audit's second repro row: the transfer confirms
    between the two lookups. Model: a transition flips after the first probe
    completes; before it the tx is pooled-unsealed, after it the tx is
    sealed-and-out-of-the-pool. The reconcile must find it in either probe —
    pre-fix both probes miss it and the reservation releases although paid."""
    service = GrantPayoutService.__new__(GrantPayoutService)
    transitioned = {"done": False}

    async def fake_sealed(self, **kwargs):
        if transitioned["done"]:
            return "found", "0x" + "ab" * 32
        return "absent", None

    def fake_pending(**kwargs):
        if not transitioned["done"]:
            return "found", "0x" + "ab" * 32
        return "absent", None

    # the transition happens as the first probe returns — whichever probe
    # runs first sees the pre-transition world, the second the post.
    async def sealed_with_transition(self, **kwargs):
        result = await fake_sealed(self, **kwargs)
        transitioned["done"] = True
        return result

    def pending_with_transition(self, **kwargs):
        result = fake_pending(**kwargs)
        transitioned["done"] = True
        return result

    monkeypatch.setattr(GrantPayoutService, "_sealed_transfer_state", sealed_with_transition)
    monkeypatch.setattr(GrantPayoutService, "_pending_transfer_probe", pending_with_transition)

    state, found = await service.reconcile_ambiguous_submit(
        to_address="0x" + "11" * 20,
        amount_ait=Decimal("40"),
        milestone_id="ms-5203",
    )
    assert state in {"sealed", "pending"}, (
        f"a transfer confirmed between the two lookups was missed by both — the release that double-pays: state={state}"
    )
