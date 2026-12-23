"""#5129: a regional vote outside the voting window must be refused.

``vote_on_regional_proposal`` checked the status but not ``voting_ends`` —
a vote was accepted and counted after the window ended, as long as the
status was still ``active``. ``cast_governance_vote`` in the same class
checks both. Done when: a regional vote outside the window is refused.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from sqlmodel import Session, select as sm_select

from coordinator_api.contexts.governance.domain.governance import Proposal as DomainProposal
from coordinator_api.contexts.governance.services.governance_service import GovernanceService


def _make_regional_proposal(session: Session) -> str:
    svc = GovernanceService(session)
    council = svc.create_regional_council("na-5129", "NA council", "NA", ["member-a"], 100.0)
    created = svc.create_regional_proposal(
        council["council_id"],
        "regional pin",
        "d",
        "budget",
        10.0,
        "proposer-5129",
    )
    return created["proposal_id"]


def _expire_window(session: Session, proposal_id: str) -> None:
    """Wind the window into the past without touching the status — the
    exact shape the audit tested: window ended two days ago, status active."""
    proposal = session.execute(sm_select(DomainProposal).where(DomainProposal.proposal_id == proposal_id)).scalar_one()
    proposal.voting_starts = datetime.now(UTC) - timedelta(days=9)
    proposal.voting_ends = datetime.now(UTC) - timedelta(days=2)
    session.add(proposal)
    session.commit()


def _power_up(session: Session, address: str) -> None:
    svc = GovernanceService(session)
    profile = svc.get_or_create_profile(address)
    profile.voting_power = 100.0
    session.add(profile)
    session.commit()


def test_vote_after_window_end_is_refused(db_session) -> None:
    """ATTACK (done-when): the window ended, the status is still active —
    the vote must be refused, not counted."""
    pid = _make_regional_proposal(db_session)
    _expire_window(db_session, pid)
    _power_up(db_session, "voter-5129")
    svc = GovernanceService(db_session)
    with pytest.raises(ValueError, match="window"):
        svc.vote_on_regional_proposal(pid, "voter-5129", "for")


def test_vote_inside_window_still_accepted(db_session) -> None:
    """CONTROL: a vote inside the window is accepted and counted."""
    pid = _make_regional_proposal(db_session)
    _power_up(db_session, "voter-5129")
    svc = GovernanceService(db_session)
    result = svc.vote_on_regional_proposal(pid, "voter-5129", "for")
    assert result is not None
    proposal = db_session.execute(sm_select(DomainProposal).where(DomainProposal.proposal_id == pid)).scalar_one()
    assert float(proposal.votes_for) == 100.0


def test_vote_before_window_start_is_refused(db_session) -> None:
    """ATTACK (the other boundary): a window that has not started yet is
    also outside it."""
    pid = _make_regional_proposal(db_session)
    proposal = db_session.execute(sm_select(DomainProposal).where(DomainProposal.proposal_id == pid)).scalar_one()
    proposal.voting_starts = datetime.now(UTC) + timedelta(days=1)
    proposal.voting_ends = datetime.now(UTC) + timedelta(days=8)
    db_session.add(proposal)
    db_session.commit()
    _power_up(db_session, "voter-5129")
    svc = GovernanceService(db_session)
    with pytest.raises(ValueError, match="window"):
        svc.vote_on_regional_proposal(pid, "voter-5129", "for")
