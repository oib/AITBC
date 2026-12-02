"""#3863: the public leaderboard must not materialize blob columns or raw feedback rows.

``GET /v1/reputation/leaderboard`` is unauthenticated at 200 req/min. Before
the fix it loaded up to ``_LEADERBOARD_MAX_CANDIDATES`` complete
``AgentReputation`` ORM rows — including the unbounded JSON columns
``reputation_history`` / ``achievements`` / ``chain_scores`` — and then loaded
EVERY approved ``CommunityFeedback`` row for ALL candidates in the last 90
days just to compute a weighted average. Tens–hundreds of MiB transient per
call.

These pins capture the emitted SQL and assert:

* the ``agent_reputation`` SELECT excludes the deferred blob columns;
* the ``community_feedback`` read is a GROUP BY aggregate — no per-row
  materialization of ``feedback_text`` / ``feedback_context``;
* the response shape is unchanged.

They also pin the ``reputation_history`` append cap: the column is a
convenience mirror of the durable ``ReputationEvent`` table, so it keeps only
the most recent entries instead of growing without bound.
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event
from sqlalchemy.engine import Engine
from sqlmodel import Session, select

from coordinator_api.contexts.reputation.domain.reputation import (
    AgentReputation,
    CommunityFeedback,
)
from coordinator_api.contexts.reputation.services.reputation_service import (
    _LEADERBOARD_MAX_CANDIDATES,
    ReputationService,
)

BASE = "/v1/reputation"

# Columns the leaderboard never reads: the unbounded JSON blobs. The SELECT
# must not carry them (defer/load_only); ``certifications`` and
# ``specialization_tags`` stay — the security component needs
# ``len(certifications)`` and the response echoes the tags.
_BLOB_COLUMNS = (
    "reputation_history",
    "achievements",
    "chain_scores",
    "active_chains",
    "service_categories",
)

_ENTRY_KEYS = {
    "rank",
    "agent_id",
    "trust_score",
    "reputation_level",
    "performance_rating",
    "reliability_score",
    "community_rating",
    "total_earnings",
    "transaction_count",
    "geographic_region",
    "specialization_tags",
}


def _big_history(n: int = 200) -> list[dict]:
    return [
        {"timestamp": f"2026-01-{(i % 28) + 1:02d}T00:00:00+00:00", "event_type": "job_completed", "i": i} for i in range(n)
    ]


def _seed_blobbed_profile(db_session: Session, agent_id: str) -> AgentReputation:
    rep = AgentReputation(
        agent_id=agent_id,
        trust_score=500.0,
        reputation_history=_big_history(),
        achievements=[f"achievement-{i}" for i in range(300)],
        chain_scores={f"chain-{i}": {"score": i, "detail": "x" * 200} for i in range(50)},
        certifications=["cert-a"],
        specialization_tags=["tag-a"],
        geographic_region="EU",
    )
    db_session.add(rep)
    db_session.commit()
    return rep


def _seed_feedback(db_session: Session, agent_id: str, n: int = 20) -> None:
    for i in range(n):
        db_session.add(
            CommunityFeedback(
                agent_id=agent_id,
                reviewer_id=f"reviewer-{agent_id}-{i}",
                overall_rating=4.0 + (i % 5) * 0.1,
                performance_rating=4.0,
                communication_rating=4.0,
                reliability_rating=4.0,
                value_rating=4.0,
                feedback_text="t" * 500,
                feedback_context={"blob": "y" * 2000, "i": i},
            )
        )
    db_session.commit()


def _capture_statements(db_engine: Engine, client: TestClient, url: str) -> tuple[list, list[str]]:
    statements: list[str] = []

    def _count(conn, cursor, statement, parameters, context, executemany):  # noqa: ANN001
        statements.append(statement)

    event.listen(db_engine, "before_cursor_execute", _count)
    try:
        resp = client.get(url)
    finally:
        event.remove(db_engine, "before_cursor_execute", _count)
    assert resp.status_code == 200
    return resp.json(), statements


def _statements_touching(statements: list[str], table: str) -> list[str]:
    return [s for s in statements if f"FROM {table}" in s or f"from {table}" in s]


class TestLeaderboardBoundedMaterialization:
    def test_reputation_select_excludes_blob_columns(self, client: TestClient, db_session: Session, db_engine: Engine) -> None:
        _seed_blobbed_profile(db_session, "agent-blob-1")
        body, statements = _capture_statements(db_engine, client, f"{BASE}/leaderboard?limit=10")

        rep_selects = _statements_touching(statements, "agent_reputation")
        assert rep_selects, "expected an agent_reputation SELECT"
        for stmt in rep_selects:
            for col in _BLOB_COLUMNS:
                assert col not in stmt, f"leaderboard SELECT still carries blob column {col}: {stmt}"

        assert len(body) == 1
        assert set(body[0]) == _ENTRY_KEYS

    def test_feedback_read_is_aggregated_not_row_materialized(
        self, client: TestClient, db_session: Session, db_engine: Engine
    ) -> None:
        _seed_blobbed_profile(db_session, "agent-fb-1")
        _seed_feedback(db_session, "agent-fb-1", n=30)
        body, statements = _capture_statements(db_engine, client, f"{BASE}/leaderboard?limit=10")

        fb_statements = _statements_touching(statements, "community_feedback")
        assert fb_statements, "expected a community_feedback read"
        for stmt in fb_statements:
            lowered = stmt.lower()
            # Must be a GROUP BY aggregate, not a full-row SELECT.
            assert "group by" in lowered, f"feedback read is not aggregated: {stmt}"
            for col in ("feedback_text", "feedback_context", "moderator_notes"):
                assert col not in lowered, f"feedback SELECT still carries {col}: {stmt}"

        assert len(body) == 1
        assert set(body[0]) == _ENTRY_KEYS

    def test_response_shape_and_ranking_unchanged(self, client: TestClient, db_session: Session, db_engine: Engine) -> None:
        for i in range(5):
            _seed_blobbed_profile(db_session, f"agent-shape-{i}")
            _seed_feedback(db_session, f"agent-shape-{i}", n=3)
        body, _ = _capture_statements(db_engine, client, f"{BASE}/leaderboard?limit=10")

        assert len(body) == 5
        assert [e["rank"] for e in body] == [1, 2, 3, 4, 5]
        scores = [e["trust_score"] for e in body]
        assert scores == sorted(scores, reverse=True)
        for entry in body:
            assert set(entry) == _ENTRY_KEYS
            assert 0.0 <= entry["trust_score"] <= 1000.0

    def test_candidate_cap_still_bounds_the_scan(self) -> None:
        """The #2475 candidate ceiling is unchanged by the projection fix."""
        assert _LEADERBOARD_MAX_CANDIDATES == 5000


class TestReputationHistoryCap:
    @pytest.mark.unit
    async def test_history_append_is_capped_but_events_stay_durable(self, db_session: Session, db_engine: Engine) -> None:
        """reputation_history keeps only the newest entries; ReputationEvent
        remains the complete durable audit trail (#3863)."""
        from coordinator_api.contexts.reputation.services.reputation_service import (
            _REPUTATION_HISTORY_MAX_ENTRIES,
        )

        service = ReputationService(db_session)
        rep = service.create_reputation_profile("agent-cap-3863")
        rep.reputation_history = [{"i": i, "event_type": "legacy"} for i in range(150)]
        db_session.add(rep)
        db_session.commit()

        await service.update_trust_score("agent-cap-3863", "job_completed", {"job_id": "j-1"})

        with Session(db_engine) as fresh:
            reread = fresh.exec(select(AgentReputation).where(AgentReputation.agent_id == "agent-cap-3863")).first()
            assert reread is not None
            assert len(reread.reputation_history) == _REPUTATION_HISTORY_MAX_ENTRIES
            assert reread.reputation_history[-1]["event_type"] == "job_completed"
            # Oldest entries were dropped from the mirror column...
            assert reread.reputation_history[0]["i"] == 150 + 1 - _REPUTATION_HISTORY_MAX_ENTRIES
            # ...but the durable ReputationEvent row was still written.
            from coordinator_api.contexts.reputation.domain.reputation import ReputationEvent

            events = fresh.exec(select(ReputationEvent).where(ReputationEvent.agent_id == "agent-cap-3863")).all()
            assert len(events) == 1
            assert events[0].event_type == "job_completed"
