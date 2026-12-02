"""Pins for #3839 (MEM-COORD-AUDITLOG-RETENTION-1) and #3840 (MEM-COORD-SQL-ALL-1).

- ``AgentTrustScore.violation_history`` is capped so the JSON column cannot
  grow the trust-score row without bound.
- ``AuditLogRetentionSweeper`` deletes ``AgentAuditLog`` rows past the
  retention window in bounded batches, keeping ``requires_investigation``
  rows.
- ``generate_transparency_report`` computes its aggregates in SQL and
  returns the same report shape.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from sqlmodel import Session, select

from coordinator_api.contexts.agent_coordination.services.audit_retention import AuditLogRetentionSweeper
from coordinator_api.contexts.agent_coordination.services.security import (
    AgentAuditLog,
    AgentTrustManager,
    AgentTrustScore,
    AuditEventType,
)
from coordinator_api.contexts.governance.domain.governance import Proposal, ProposalStatus, Vote, VoteType
from coordinator_api.contexts.governance.services.governance_service import GovernanceService


def _audit_log(**kwargs) -> AgentAuditLog:
    defaults = {
        "event_type": AuditEventType.WORKFLOW_CREATED,
        "event_data": {"k": "v"},
    }
    defaults.update(kwargs)
    return AgentAuditLog(**defaults)


@pytest.mark.asyncio
async def test_violation_history_is_capped(db_session):
    """Repeated violations keep only the most recent _MAX_VIOLATION_HISTORY entries."""
    from coordinator_api.contexts.agent_coordination.services.security import _MAX_VIOLATION_HISTORY

    manager = AgentTrustManager(db_session)
    for _ in range(_MAX_VIOLATION_HISTORY + 10):
        await manager.update_trust_score("agent", "agent-1", execution_success=False, security_violation=True)

    row = db_session.scalar(
        select(AgentTrustScore).where(AgentTrustScore.entity_type == "agent", AgentTrustScore.entity_id == "agent-1")
    )
    assert row is not None
    assert len(row.violation_history) == _MAX_VIOLATION_HISTORY
    # The authoritative counter still reflects every violation.
    assert row.security_violations == _MAX_VIOLATION_HISTORY + 10


def test_audit_retention_deletes_old_rows_keeps_flagged_and_recent(db_engine, db_session):
    """Old non-flagged rows are purged; flagged and in-window rows survive."""
    now = datetime.now(UTC).replace(tzinfo=None)
    old = now - timedelta(days=60)
    rows = [_audit_log(timestamp=old) for _ in range(5)] + [
        _audit_log(timestamp=old, requires_investigation=True),
        _audit_log(timestamp=now),
    ]
    for row in rows:
        db_session.add(row)
    db_session.commit()

    sweeper = AuditLogRetentionSweeper(
        retention_days=30,
        batch_size=2,
        session_factory=lambda: Session(db_engine),
    )
    counts = sweeper.run_once()
    assert counts == {"deleted": 5, "failed": 0}

    remaining = db_session.scalars(select(AgentAuditLog)).all()
    assert len(remaining) == 2
    assert all(r.requires_investigation or r.timestamp >= now - timedelta(days=30) for r in remaining)


def test_audit_retention_respects_max_per_run(db_engine, db_session):
    """A large backlog is drained across sweeps, not in one unbounded delete."""
    old = datetime.now(UTC).replace(tzinfo=None) - timedelta(days=60)
    for _ in range(5):
        db_session.add(_audit_log(timestamp=old))
    db_session.commit()

    sweeper = AuditLogRetentionSweeper(
        retention_days=30,
        batch_size=2,
        max_per_run=3,
        session_factory=lambda: Session(db_engine),
    )
    assert sweeper.run_once() == {"deleted": 3, "failed": 0}
    assert sweeper.run_once() == {"deleted": 2, "failed": 0}
    assert db_session.scalars(select(AgentAuditLog)).all() == []


def test_transparency_report_uses_sql_aggregates(db_session):
    """The report returns the same fields computed from aggregate queries."""
    now = datetime.now(UTC)
    succeeded = Proposal(
        proposer_id="p1",
        title="succeeded",
        description="d",
        status=ProposalStatus.SUCCEEDED,
        voting_starts=now,
        voting_ends=now,
    )
    draft = Proposal(
        proposer_id="p2",
        title="draft",
        description="d",
        status=ProposalStatus.DRAFT,
        voting_starts=now,
        voting_ends=now,
    )
    db_session.add(succeeded)
    db_session.add(draft)
    db_session.add(Vote(proposal_id=succeeded.proposal_id, voter_id="v1", vote_type=VoteType.FOR, voting_power_used=10.0))
    db_session.add(Vote(proposal_id=succeeded.proposal_id, voter_id="v2", vote_type=VoteType.AGAINST, voting_power_used=5.5))
    db_session.commit()

    report = GovernanceService(db_session).generate_transparency_report("2026-Q1")
    assert report.total_proposals == 2
    assert report.passed_proposals == 1
    assert report.active_voters == 2
    assert report.total_voting_power_participated == pytest.approx(15.5)
