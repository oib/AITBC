"""#5236 (AUDIT-COORD-DISPUTE-MEMORY-AFTER-FAILED-SAVE-1): after a failed save
the dispute leaves the in-memory cache — the next read loads the database.

The auditor's evidence: the third, deciding vote's save fails once. The
voter correctly gets an error (#5187 fault 6), but the mutated object stays
in the hot cache — the running service shows resolved/3 votes while the
database carries voting/2. Repeating the vote is refused ("Cannot vote,
dispute is resolved") and only a restart unsticks it.

Done when: a test lets one save fail, sees the stored state afterwards, and
the same vote can be repeated.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock

import pytest

from coordinator_api.contexts.governance.services.dispute_resolution import (
    DisputeResolutionService,
    DisputeStatus,
)

CLIENT = "0x" + "11" * 20
PROVIDER = "0x" + "22" * 20
ARB1 = "0x" + "aa" * 20
ARB2 = "0x" + "bb" * 20
ARB3 = "0x" + "cc" * 20


def _lockable_service(db_engine):
    """A service whose commit can be armed to fail — the #5187 fault-6 rig."""
    from sqlmodel import Session

    armed = {"locked": False}

    def factory():
        session = Session(db_engine)
        real_commit = session.commit
        session.commit = MagicMock(
            side_effect=lambda: (_ for _ in ()).throw(RuntimeError("database is locked")) if armed["locked"] else real_commit()
        )
        return session

    return DisputeResolutionService(session_factory=factory), armed


def _votable(svc: DisputeResolutionService, did: str) -> None:
    """Land the case in voting_phase in the database BEFORE any arming — the
    evidence-to-voting flip saves on the first vote, and an armed failure
    must strike the vote's own save, not the flip's."""
    d = svc.get_dispute(did)
    assert d is not None
    d.evidence_deadline = datetime.now(UTC) - timedelta(seconds=1)
    d.status = DisputeStatus.voting_phase
    svc._save_dispute(d)
    for a in (ARB1, ARB2, ARB3):
        svc.register_arbitrator(a)


def _file(svc: DisputeResolutionService) -> str:
    return svc.file_dispute(
        job_id="job-5236", client=CLIENT, provider=PROVIDER, amount=10_000, reason="r", filed_by=CLIENT
    ).dispute_id


def test_p1_failed_deciding_vote_reloads_the_database_truth(db_engine):
    """The audit verbatim: fail the third vote's save — the service must
    show the stored state (voting, two votes), not the phantom."""
    svc, armed = _lockable_service(db_engine)
    did = _file(svc)
    _votable(svc, did)
    svc.cast_vote(did, ARB1, "client_wins", "r", 5000)
    svc.cast_vote(did, ARB2, "client_wins", "r", 5000)
    armed["locked"] = True
    with pytest.raises(Exception, match="locked"):
        svc.cast_vote(did, ARB3, "client_wins", "r", 5000)
    # the stored truth: two votes, still voting — in the SERVICE, not only the DB
    d = svc.get_dispute(did)
    assert d is not None
    assert len(d.votes) == 2, f"memory carries the phantom third vote — {len(d.votes)} votes"
    assert d.status == DisputeStatus.voting_phase, f"memory carries the phantom resolution — {d.status}"


def test_p2_the_same_vote_can_be_repeated(db_engine):
    """Done-when verbatim: the repeat is not refused as 'dispute is resolved'
    and decides the case exactly once."""
    svc, armed = _lockable_service(db_engine)
    did = _file(svc)
    _votable(svc, did)
    svc.cast_vote(did, ARB1, "client_wins", "r", 5000)
    svc.cast_vote(did, ARB2, "client_wins", "r", 5000)
    armed["locked"] = True
    with pytest.raises(Exception, match="locked"):
        svc.cast_vote(did, ARB3, "client_wins", "r", 5000)
    armed["locked"] = False
    # the repeat must not hit "Cannot vote, dispute is resolved"
    assert svc.cast_vote(did, ARB3, "client_wins", "r", 5000) is True
    d = svc.get_dispute(did)
    assert d is not None and d.status == DisputeStatus.resolved
    assert len(d.votes) == 3


def test_p3_failed_nondeciding_vote_also_drops_the_phantom(db_engine):
    """The hole is not quorum-shaped: ANY failed save leaves memory ahead of
    the record. The first vote's failed save must not stick either."""
    svc, armed = _lockable_service(db_engine)
    did = _file(svc)
    _votable(svc, did)
    armed["locked"] = True
    with pytest.raises(Exception, match="locked"):
        svc.cast_vote(did, ARB1, "client_wins", "r", 5000)
    d = svc.get_dispute(did)
    assert d is not None
    assert len(d.votes) == 0, f"the unsaved vote still shows — {len(d.votes)} votes in memory"


def test_p4_successful_save_keeps_the_live_cache_control(db_engine):
    """Control: the happy path is unchanged — a saved dispute stays hot in
    memory (the read-through cache contract), and terminal eviction still
    fires on resolution (#3852)."""
    svc, armed = _lockable_service(db_engine)
    did = _file(svc)
    assert did in svc._disputes, "a live dispute belongs in the hot cache"
    _votable(svc, did)
    for arb in (ARB1, ARB2, ARB3):
        svc.cast_vote(did, arb, "client_wins", "r", 5000)
    assert svc.get_dispute(did).status == DisputeStatus.resolved
