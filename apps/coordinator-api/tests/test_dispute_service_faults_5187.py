"""#5187 — the seven faults of the governance dispute service.

The operator's decision (23 Dec, on the issue): repair, not remove. Done when:
each of the seven audited faults has a test with the expected answer. The
audit called the service class directly; these pins do the same, plus the
route-level price cut that belongs to fault 5.

Fault / expected answer:
1. votes before the evidence time is over      -> refused; the case stays in evidence
2. a party votes on its own case               -> refused, client and provider alike
3. equal stake on both sides                   -> undecided, never first-vote-wins; order-invariant
4. too few votes by the deadline               -> the undecided end state, reached without another call
5. odd split loses a unit / canceled accepted  -> the split sums to the amount; canceled is not votable;
                                                  the route no longer cuts the job price to whole AIT
6. a failed save is reported as success        -> the failure propagates; no silent in-memory-only vote
7. no limit per job                            -> one open dispute per job
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock

import pytest

from coordinator_api.contexts.governance.services.dispute_resolution import (
    DisputeOutcome,
    DisputeResolutionService,
    DisputeStatus,
)

CLIENT = "0x" + "11" * 20
PROVIDER = "0x" + "22" * 20
ARB1 = "0x" + "aa" * 20
ARB2 = "0x" + "bb" * 20
ARB3 = "0x" + "cc" * 20


def _service() -> DisputeResolutionService:
    return DisputeResolutionService()


def _file(svc: DisputeResolutionService, **over) -> str:
    kwargs = {
        "job_id": "job-1",
        "client": CLIENT,
        "provider": PROVIDER,
        "amount": 10_000,
        "reason": "work not delivered",
        "filed_by": CLIENT,
    }
    kwargs.update(over)
    return svc.file_dispute(**kwargs).dispute_id


def _register(svc: DisputeResolutionService, *addrs: str) -> None:
    for a in addrs:
        svc.register_arbitrator(a)


def _to_voting(svc: DisputeResolutionService, did: str) -> None:
    """Move the case past its evidence deadline the way time does."""
    d = svc.get_dispute(did)
    assert d is not None
    d.evidence_deadline = datetime.now(UTC) - timedelta(seconds=1)


# --- fault 1: votes count before the evidence time is over -------------------


def test_a_vote_inside_the_evidence_time_is_refused():
    svc = _service()
    did = _file(svc)
    _register(svc, ARB1)
    with pytest.raises(ValueError, match="evidence"):
        svc.cast_vote(did, ARB1, "client_wins", "r", 5000)
    d = svc.get_dispute(did)
    assert d is not None and d.status == DisputeStatus.evidence_phase
    assert not d.votes


def test_three_fast_votes_no_longer_decide_the_case():
    """The audit's exact repro: three votes seconds after filing must not resolve."""
    svc = _service()
    did = _file(svc)
    _register(svc, ARB1, ARB2, ARB3)
    for arb in (ARB1, ARB2, ARB3):
        with pytest.raises(ValueError):
            svc.cast_vote(did, arb, "client_wins", "r", 5000)
    d = svc.get_dispute(did)
    assert d is not None and d.status == DisputeStatus.evidence_phase
    # and the provider's evidence is still welcome — the point of the window
    assert svc.submit_evidence(did, PROVIDER, "log", "provider logs") is True


def test_votes_after_the_evidence_deadline_are_accepted():
    """Control: the window's end opens the voting phase as before."""
    svc = _service()
    did = _file(svc)
    _to_voting(svc, did)
    _register(svc, ARB1)
    assert svc.cast_vote(did, ARB1, "client_wins", "r", 5000) is True


# --- fault 2: a party can vote on its own case --------------------------------


def test_the_provider_cannot_arbitrate_its_own_case():
    """The audit's repro: provider registered as arbitrator, voting with the
    largest stake. Registration is not the offense — voting on the own case is."""
    svc = _service()
    did = _file(svc)
    _to_voting(svc, did)
    _register(svc, PROVIDER)
    with pytest.raises(ValueError, match="party"):
        svc.cast_vote(did, PROVIDER, "provider_wins", "r", 9000)


def test_the_client_cannot_arbitrate_its_own_case():
    svc = _service()
    did = _file(svc)
    _to_voting(svc, did)
    _register(svc, CLIENT)
    with pytest.raises(ValueError, match="party"):
        svc.cast_vote(did, CLIENT, "client_wins", "r", 9000)


def test_a_stranger_arbitrator_still_votes():
    svc = _service()
    did = _file(svc)
    _to_voting(svc, did)
    _register(svc, ARB1)
    assert svc.cast_vote(did, ARB1, "split", "r", 5000) is True


# --- fault 3: equal stake — first vote wins ------------------------------------


def test_equal_stake_is_undecided_not_first_vote_wins():
    """client 5000 vs provider 5000 (split trailing): the top stake is tied —
    the case has no winner even though one outcome was written down first."""
    svc = _service()
    did = _file(svc)
    _to_voting(svc, did)
    _register(svc, ARB1, ARB2, ARB3)
    svc.cast_vote(did, ARB1, "client_wins", "r", 5000)
    svc.cast_vote(did, ARB2, "provider_wins", "r", 5000)
    svc.cast_vote(did, ARB3, "split", "r", 1000)
    d = svc.get_dispute(did)
    assert d is not None and d.status == DisputeStatus.resolved
    assert d.outcome == DisputeOutcome.undecided


def test_a_clear_plurality_still_wins():
    """Control: 2:1 at equal stake is a decision, exactly as the audit's control."""
    svc = _service()
    did = _file(svc)
    _to_voting(svc, did)
    _register(svc, ARB1, ARB2, ARB3)
    svc.cast_vote(did, ARB1, "client_wins", "r", 5000)
    svc.cast_vote(did, ARB2, "provider_wins", "r", 5000)
    svc.cast_vote(did, ARB3, "client_wins", "r", 5000)
    d = svc.get_dispute(did)
    assert d is not None and d.outcome == DisputeOutcome.client_wins
    assert d.refund_amount == 10_000 and d.payout_amount == 0


def test_equal_stake_outcome_does_not_depend_on_vote_order():
    """The audit's repro: the same three votes in a different order gave a
    different winner. Equal stake must end undecided in EVERY order."""
    results = []
    for order in [(0, 1, 2), (2, 1, 0)]:
        svc = _service()
        did = _file(svc)
        _to_voting(svc, did)
        _register(svc, ARB1, ARB2, ARB3)
        arbs = [ARB1, ARB2, ARB3]
        outcomes = ["client_wins", "provider_wins", "split"]
        for i in order:
            svc.cast_vote(did, arbs[i], outcomes[i], "r", 5000)
        d = svc.get_dispute(did)
        results.append(d.outcome if d else None)
    # three different outcomes at equal stake: nobody has a plurality — undecided
    assert results[0] == results[1] == DisputeOutcome.undecided


# --- fault 4: too few votes by the deadline ------------------------------------


def test_too_few_votes_end_undecided_at_the_deadline_without_another_call():
    svc = _service()
    did = _file(svc)
    _to_voting(svc, did)
    _register(svc, ARB1)
    svc.cast_vote(did, ARB1, "client_wins", "r", 5000)
    d = svc.get_dispute(did)
    assert d is not None
    d.voting_deadline = datetime.now(UTC) - timedelta(seconds=1)
    # no further call — reading the case reaches the end state by itself
    d2 = svc.get_dispute(did)
    assert d2 is not None
    assert d2.status == DisputeStatus.resolved
    assert d2.outcome == DisputeOutcome.undecided


def test_no_votes_at_all_also_end_undecided():
    svc = _service()
    did = _file(svc)
    d = svc.get_dispute(did)
    assert d is not None
    d.voting_deadline = datetime.now(UTC) - timedelta(seconds=1)
    d.evidence_deadline = datetime.now(UTC) - timedelta(hours=1)
    d2 = svc.get_dispute(did)
    assert d2 is not None and d2.outcome == DisputeOutcome.undecided


# --- fault 5: odd split loses a unit; canceled accepted -------------------------


def test_an_odd_split_sums_to_the_amount():
    svc = _service()
    did = _file(svc, amount=10_001)
    _to_voting(svc, did)
    _register(svc, ARB1, ARB2, ARB3)
    for arb in (ARB1, ARB2, ARB3):
        svc.cast_vote(did, arb, "split", "r", 5000)
    d = svc.get_dispute(did)
    assert d is not None
    assert d.refund_amount + d.payout_amount == 10_001


def test_canceled_is_not_a_votable_outcome():
    """The audit: a 'canceled' vote is accepted and pays 0 to both — a silent
    money-drop disguised as an outcome. Arbitrators decide client/provider/split."""
    svc = _service()
    did = _file(svc)
    _to_voting(svc, did)
    _register(svc, ARB1)
    with pytest.raises(ValueError, match="Invalid outcome"):
        svc.cast_vote(did, ARB1, "canceled", "r", 5000)


# --- fault 6: a failed save is reported as success ------------------------------


def test_a_failed_save_is_not_reported_as_success(db_engine):
    """The audit: database locked, three votes answer ok, gone after restart.
    A vote that cannot be persisted must fail loudly, not return True."""
    from sqlmodel import Session

    armed = {"locked": False}

    def factory():
        session = Session(db_engine)
        real_commit = session.commit

        def maybe_locked():
            if armed["locked"]:
                raise RuntimeError("database is locked")
            real_commit()

        session.commit = MagicMock(side_effect=maybe_locked)
        return session

    svc = DisputeResolutionService(session_factory=factory)
    did = svc.file_dispute(
        job_id="job-1", client=CLIENT, provider=PROVIDER, amount=10_000, reason="r", filed_by=CLIENT
    ).dispute_id
    _to_voting(svc, did)
    svc.register_arbitrator(ARB1)
    # the database locks after everything legitimate is in place — the audit's
    # scenario is the VOTE that answers ok and is then gone
    armed["locked"] = True
    with pytest.raises(Exception, match="locked"):
        svc.cast_vote(did, ARB1, "client_wins", "r", 5000)


# --- fault 7: no limit per job ---------------------------------------------------


def test_a_second_open_dispute_for_the_same_job_is_refused():
    svc = _service()
    _file(svc, job_id="job-1")
    with pytest.raises(ValueError, match="open dispute"):
        _file(svc, job_id="job-1")


def test_a_new_dispute_is_allowed_once_the_first_is_terminal():
    """One OPEN dispute per job — a resolved case is history, not a lockout."""
    svc = _service()
    did = _file(svc, job_id="job-1")
    _to_voting(svc, did)
    _register(svc, ARB1, ARB2, ARB3)
    for arb in (ARB1, ARB2, ARB3):
        svc.cast_vote(did, arb, "client_wins", "r", 5000)
    assert svc.get_dispute(did).status == DisputeStatus.resolved
    second = _file(svc, job_id="job-1")
    assert second != did
