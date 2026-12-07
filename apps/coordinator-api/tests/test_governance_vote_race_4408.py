"""#4408 pins: governance vote dedupe + tally race (AUDIT-VAR-COORD-GOV-VOTE-
DEDUPE-AND-TALLY-RACE-1) — the #1610/#3064 fixes that landed in
apps/governance only.

- ``votes`` carries ``uq_votes_proposal_voter_ci`` on
  ``(proposal_id, lower(voter_id))`` so the check-then-insert scan has a
  DB backstop (case-insensitive, matching the service's dedupe).
- ``cast_governance_vote`` / ``vote_on_regional_proposal`` bump the
  proposal tally with one atomic ``UPDATE ... SET col = col + :power``
  instead of an ORM read-modify-write.
- An IntegrityError on the unique index maps to ``DuplicateVoteError``
  (a ``ValueError``) and rolls back the tally bump; the
  ``/proposals/{id}/vote`` route maps it to 409.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import Update
from sqlalchemy.exc import IntegrityError
from sqlmodel import select

from coordinator_api.contexts.governance.domain.governance import (
    GovernanceProfile,
    Proposal,
    ProposalStatus,
    Vote,
    VoteType,
)
from coordinator_api.contexts.governance.services.governance_service import (
    DuplicateVoteError,
    GovernanceService,
)


def _proposal(db_session, **overrides) -> Proposal:
    now = datetime.now(UTC).replace(tzinfo=None)
    fields = {
        "proposer_id": "gov_proposer",
        "title": "t",
        "description": "d",
        "status": ProposalStatus.ACTIVE,
        "voting_starts": now - timedelta(hours=1),
        "voting_ends": now + timedelta(days=7),
    }
    fields.update(overrides)
    p = Proposal(**fields)
    db_session.add(p)
    db_session.commit()
    db_session.refresh(p)
    return p


def _profile(db_session, user_id: str = "alice-4408", power: float = 5.0) -> GovernanceProfile:
    profile = GovernanceProfile(user_id=user_id, voting_power=power)
    db_session.add(profile)
    db_session.commit()
    db_session.refresh(profile)
    return profile


def test_unique_index_rejects_direct_duplicate_insert(db_session) -> None:
    """The DB backstop: two rows with the same (proposal_id, voter_id)
    cannot both land — even bypassing the service's check-then-insert."""
    proposal = _proposal(db_session)
    profile = _profile(db_session)
    db_session.add(
        Vote(
            proposal_id=proposal.proposal_id,
            voter_id=profile.profile_id,
            vote_type=VoteType.FOR,
            voting_power_used=1.0,
        )
    )
    db_session.commit()
    db_session.add(
        Vote(
            proposal_id=proposal.proposal_id,
            voter_id=profile.profile_id,
            vote_type=VoteType.AGAINST,
            voting_power_used=1.0,
        )
    )
    with pytest.raises(IntegrityError):
        db_session.commit()
    db_session.rollback()


def test_unique_index_is_case_insensitive(db_session) -> None:
    """lower(voter_id) in the index keys — 'Alice'/'alice' racers collide."""
    proposal = _proposal(db_session)
    db_session.add(
        Vote(
            proposal_id=proposal.proposal_id,
            voter_id="Alice-4408",
            vote_type=VoteType.FOR,
            voting_power_used=1.0,
        )
    )
    db_session.commit()
    db_session.add(
        Vote(
            proposal_id=proposal.proposal_id,
            voter_id="alice-4408",
            vote_type=VoteType.FOR,
            voting_power_used=1.0,
        )
    )
    with pytest.raises(IntegrityError):
        db_session.commit()
    db_session.rollback()


def test_tally_bump_is_a_single_atomic_update(db_session, monkeypatch) -> None:
    """The proposal counter moves via UPDATE ... SET col = col + :power —
    evaluated inside the database, not an ORM read-modify-write."""
    profile = _profile(db_session)
    proposal = _proposal(db_session, proposer_id=profile.profile_id)
    statements = []
    real_execute = db_session.execute

    def _spy(stmt, *args, **kwargs):
        statements.append(stmt)
        return real_execute(stmt, *args, **kwargs)

    monkeypatch.setattr(db_session, "execute", _spy)
    GovernanceService(db_session).cast_governance_vote(proposal.proposal_id, "alice-4408", "for")

    updates = [s for s in statements if isinstance(s, Update)]
    assert len(updates) == 1
    sql = str(updates[0].compile(compile_kwargs={"literal_binds": True})).replace(" ", "")
    assert "votes_for=(proposals.votes_for+" in sql
    db_session.refresh(proposal)
    assert proposal.votes_for == 5.0


def _unique_violation() -> IntegrityError:
    """The IntegrityError sqlite raises when the unique index rejects the
    vote insert — the shape a real racer produces at commit time."""
    return IntegrityError(
        "INSERT INTO votes ...",
        {},
        Exception("UNIQUE constraint failed: index 'uq_votes_proposal_voter_ci'"),
    )


def test_integrity_error_maps_to_duplicate_and_rolls_back_tally(db_session, monkeypatch) -> None:
    """A racer landing between the duplicate scan and commit hits the
    unique index; the service maps it to DuplicateVoteError and the tally
    bump rolls back with the failed transaction."""
    profile = _profile(db_session)
    proposal = _proposal(db_session, proposer_id=profile.profile_id)

    def _racing_commit():
        raise _unique_violation()

    monkeypatch.setattr(db_session, "commit", _racing_commit)
    with pytest.raises(DuplicateVoteError, match="already voted"):
        GovernanceService(db_session).cast_governance_vote(proposal.proposal_id, "alice-4408", "for")

    # Rollback reverted the atomic tally bump along with the vote insert.
    db_session.expire_all()
    fresh = db_session.exec(select(Proposal).where(Proposal.proposal_id == proposal.proposal_id)).one()
    assert fresh.votes_for == 0.0
    assert db_session.exec(select(Vote).where(Vote.proposal_id == proposal.proposal_id)).all() == []


def test_unrelated_integrity_error_propagates(db_session, monkeypatch) -> None:
    """Only the vote-unique index maps to DuplicateVoteError — an unrelated
    integrity failure (FK, PK) stays visible as IntegrityError."""
    profile = _profile(db_session)
    proposal = _proposal(db_session, proposer_id=profile.profile_id)

    def _bad_commit():
        raise IntegrityError("INSERT INTO votes ...", {}, Exception("FOREIGN KEY constraint failed"))

    monkeypatch.setattr(db_session, "commit", _bad_commit)
    with pytest.raises(IntegrityError):
        GovernanceService(db_session).cast_governance_vote(proposal.proposal_id, "alice-4408", "for")


def test_duplicate_vote_error_is_a_value_error(db_session) -> None:
    """Sequential-path duplicate raises the same error type the IntegrityError
    path raises — and it stays a ValueError for existing handlers."""
    profile = _profile(db_session)
    proposal = _proposal(db_session, proposer_id=profile.profile_id)
    svc = GovernanceService(db_session)
    svc.cast_governance_vote(proposal.proposal_id, "alice-4408", "for")
    with pytest.raises(DuplicateVoteError, match="already voted"):
        svc.cast_governance_vote(proposal.proposal_id, "alice-4408", "against")


def test_regional_vote_path_shares_the_backstop(db_session, monkeypatch) -> None:
    """vote_on_regional_proposal writes the same votes table — its race hits
    the same index and maps to DuplicateVoteError instead of a bare 500."""
    profile = _profile(db_session)
    proposal = _proposal(db_session, proposer_id=profile.profile_id)
    svc = GovernanceService(db_session)

    def _racing_commit():
        raise _unique_violation()

    monkeypatch.setattr(db_session, "commit", _racing_commit)
    with pytest.raises(DuplicateVoteError, match="already voted"):
        svc.vote_on_regional_proposal(proposal.proposal_id, "alice-4408", "for")
