"""#5128: two votes at the same moment must both count.

``EconomicProposalService.vote`` read the proposal, added the voting power
in Python (``votes_for += voting_power``) and wrote the total back — a
classic lost update: the later writer overwrites the earlier one's tally
while both vote rows are stored. The auditor reproduced it with two
sessions, 10 and 7 for: both votes stored, ``votes_for`` 7.

Done when: the tally equals the sum of the stored votes after parallel
votes. Direction: the #4408 atomic database increment.
"""

from __future__ import annotations

from decimal import Decimal

import pytest
from sqlmodel import Session, select as sm_select

from coordinator_api.contexts.governance.domain.economic_proposal import (
    EconomicParameterProposal,
    EconomicProposalStatus,
)
from coordinator_api.contexts.governance.services.economic_proposal_service import (
    EconomicProposalService,
)


def _seed_proposal(session: Session) -> EconomicParameterProposal:
    p = EconomicParameterProposal(
        proposer_id="user-a",
        parameter_name="fee-5128",
        current_value=Decimal("1.0"),
        proposed_value=Decimal("2.0"),
        status=EconomicProposalStatus.ACTIVE,
    )
    session.add(p)
    session.commit()
    session.refresh(p)
    return p


def _tally(session: Session, proposal_id) -> Decimal:
    p = session.execute(sm_select(EconomicParameterProposal).where(EconomicParameterProposal.id == proposal_id)).scalar_one()
    return Decimal(str(p.votes_for))


def test_parallel_votes_both_count(db_engine) -> None:
    """ATTACK (the auditor's exact repro): two sessions that both read the
    proposal before either commits — both votes are stored, so the tally
    must be the sum. Pre-fix the later writer overwrites: 7, not 17."""
    with Session(db_engine) as seed:
        proposal = _seed_proposal(seed)
        pid = proposal.id

    with Session(db_engine) as session_a, Session(db_engine) as session_b:
        svc_a = EconomicProposalService(session_a)
        svc_b = EconomicProposalService(session_b)
        # Both sessions load the proposal row BEFORE either vote commits —
        # the identity map then serves the stale tally=0 copy to the second
        # voter even though the sessions execute sequentially. This is the
        # auditor's interleaving, deterministic. The references must be
        # KEPT: the identity map weak-references clean objects, so the
        # references must stay live — a collected row reloads fresh inside
        # vote() and masks the race.
        pa = svc_a.get_proposal(pid)
        pb = svc_b.get_proposal(pid)
        assert pa is not None and pb is not None, "the preload is the reproduction — it must succeed"
        svc_a.vote(pid, "for", voting_power=10.0, voter_id="voter-a-5128")
        svc_b.vote(pid, "for", voting_power=7.0, voter_id="voter-b-5128")

    with Session(db_engine) as check:
        tally = _tally(check, pid)
        assert tally == Decimal("17"), f"lost update: tally {tally} — one vote overwritten"


def test_sequential_votes_still_tally(db_engine) -> None:
    """CONTROL: the sequential path was never broken."""
    with Session(db_engine) as seed:
        proposal = _seed_proposal(seed)
        pid = proposal.id

    with Session(db_engine) as session_a, Session(db_engine) as session_b:
        EconomicProposalService(session_a).vote(pid, "for", voting_power=10.0, voter_id="voter-a-5128")
    with Session(db_engine) as session_b:
        EconomicProposalService(session_b).vote(pid, "for", voting_power=7.0, voter_id="voter-b-5128")

    with Session(db_engine) as check:
        assert _tally(check, pid) == Decimal("17")


def test_against_column_parallel_count(db_engine) -> None:
    """ATTACK (same race on another column): two parallel AGAINST votes
    must both count — the atomic increment must cover every tally column,
    not just votes_for. (Different columns do not race: the ORM writes
    only dirty attributes, so a for/against pair never loses data.)"""
    with Session(db_engine) as seed:
        proposal = _seed_proposal(seed)
        pid = proposal.id

    with Session(db_engine) as session_a, Session(db_engine) as session_b:
        svc_a = EconomicProposalService(session_a)
        svc_b = EconomicProposalService(session_b)
        pa = svc_a.get_proposal(pid)
        pb = svc_b.get_proposal(pid)
        assert pa is not None and pb is not None
        svc_a.vote(pid, "against", voting_power=5.0, voter_id="voter-a-5128")
        svc_b.vote(pid, "against", voting_power=3.0, voter_id="voter-b-5128")

    with Session(db_engine) as check:
        p = check.execute(sm_select(EconomicParameterProposal).where(EconomicParameterProposal.id == pid)).scalar_one()
        assert Decimal(str(p.votes_against)) == Decimal("8"), f"lost update on votes_against: {p.votes_against}"


def test_duplicate_vote_still_refused(db_engine) -> None:
    """CONTROL: one vote per voter is unchanged."""
    with Session(db_engine) as seed:
        proposal = _seed_proposal(seed)
        pid = proposal.id

    with Session(db_engine) as session:
        svc = EconomicProposalService(session)
        svc.vote(pid, "for", voting_power=10.0, voter_id="voter-a-5128")
    with Session(db_engine) as session:
        svc = EconomicProposalService(session)
        with pytest.raises(ValueError, match="already voted"):
            svc.vote(pid, "for", voting_power=10.0, voter_id="voter-a-5128")
