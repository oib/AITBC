"""Regression pins for #3817 (MEM-COORD-SQL-MATERIALIZE-1).

The coordinator-api hot paths materialized whole tables / wide ORM rows where
only aggregates or a few columns were needed:

* the miner-dispatch scan loaded up to 500 full Job rows incl. the
  megabyte-class payload/result/receipt JSON blobs — the scan gates only read
  a blob for the rare zk-required row and the single claimed job, so the
  columns are deferred and lazy-load per row instead;
* ``GET /users/{id}/transactions`` read the user's entire history — it is
  paginated now (shape unchanged, ``total`` reports the full count);
* market stats / cross-chain reputation analytics aggregated in python over
  every row — the aggregation is pushed into SQL;
* ``GET /market/pricing/{model}`` loaded the whole GPU registry before
  filtering — the substring filter runs in SQL now.
"""

from __future__ import annotations

from decimal import Decimal

import pytest
from sqlmodel import Session

from aitbc.auth import create_access_token
from aitbc_shared import MarketOffer

from coordinator_api.contexts.infrastructure.domain import Miner, User
from coordinator_api.contexts.infrastructure.domain.user import Transaction
from coordinator_api.contexts.infrastructure.services.jobs import JobService
from coordinator_api.contexts.market.services.market import MarketService
from coordinator_api.contexts.reputation.domain.reputation import AgentReputation, ReputationLevel
from coordinator_api.schemas import JobCreate


def _miner(miner_id: str) -> Miner:
    return Miner(
        id=miner_id,
        concurrency=4,
        inflight=0,
        status="ONLINE",
        extra_metadata={},
        capabilities={},
    )


@pytest.fixture
def job_service(db_session):
    return JobService(db_session)


def test_dispatch_scan_does_not_eagerly_load_blob_columns(db_session, db_engine, job_service):
    """The scan window SELECT must not drag payload/result/receipt along.

    Attribute-level inspection cannot pin this: the claim COMMIT expires every
    instance, so a post-hoc attribute read would reload even correctly deferred
    columns. The behavioural pin is the SQL itself — the scan's window query
    (the only job-table SELECT with ORDER BY) must leave the blob columns out,
    and blob lazy-loads (per-row SELECTs of the deferred columns) may happen at
    most for the single claimed job.
    """
    from sqlalchemy import event

    statements: list[str] = []

    def _capture(conn, cursor, statement, parameters, context, executemany):  # noqa: ANN001
        statements.append(statement)

    db_session.add(_miner("miner-scan-defer"))
    db_session.commit()

    big_blob = {"type": "inference", "prompt": "x" * 4096}
    for _ in range(3):
        job_service.create_job(
            client_id="client1",
            req=JobCreate(payload=dict(big_blob), ttl_seconds=900),
        )
    db_session.commit()
    db_session.expunge_all()

    event.listen(db_engine, "before_cursor_execute", _capture)
    try:
        miner = db_session.get(Miner, "miner-scan-defer")
        claimed = job_service.acquire_next_job(miner)
    finally:
        event.remove(db_engine, "before_cursor_execute", _capture)
    assert claimed is not None

    import re

    scan_queries = [stmt for stmt in statements if "FROM job" in stmt and "ORDER BY" in stmt]
    assert scan_queries, "expected the dispatch scan SELECT in the captured SQL"
    blob_ref = re.compile(r"job\.(payload|result|receipt)\b")
    for stmt in scan_queries:
        select_clause = stmt.split("FROM job")[0]
        assert not blob_ref.search(select_clause), select_clause

    # Deferred blob loads touch exactly the columns and at most the one claimed row.
    blob_loads = [
        stmt
        for stmt in statements
        if blob_ref.search(stmt.split("FROM job")[0]) and "FROM job" in stmt and "ORDER BY" not in stmt
    ]
    assert len(blob_loads) <= 1


def test_dispatched_job_lazy_loads_full_payload(db_session, job_service):
    """The deferral must be transparent: the claimed job still serves its payload."""
    db_session.add(_miner("miner-scan-claim"))
    db_session.commit()

    payload = {"type": "inference", "prompt": "hello"}
    job_service.create_job(client_id="client1", req=JobCreate(payload=dict(payload), ttl_seconds=900))
    db_session.expunge_all()

    miner = db_session.get(Miner, "miner-scan-claim")
    claimed = job_service.acquire_next_job(miner)
    assert claimed is not None
    assigned = job_service.to_assigned(claimed)
    assert assigned.payload["prompt"] == "hello"
    assert assigned.payload["type"] == "inference"


def _auth_headers(user_id: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {create_access_token(user_id, 'client')}"}


def _seed_transactions(db_session, user_id: str, count: int) -> None:
    for i in range(count):
        db_session.add(
            Transaction(
                id=f"tx-{user_id}-{i}",
                user_id=user_id,
                wallet_id=None,
                type="payment",
                status="confirmed",
                amount=Decimal("1.0"),
                fee=Decimal("0.0"),
                description=f"tx {i}",
            )
        )
    db_session.commit()


def test_user_transactions_default_page_is_bounded(client, db_session):
    db_session.add(User(id="tx-user", email="tx-user@example.com", username="tx-user"))
    db_session.commit()
    _seed_transactions(db_session, "tx-user", 250)

    resp = client.get("/v1/users/tx-user/transactions", headers=_auth_headers("tx-user"))
    assert resp.status_code == 200
    body = resp.json()
    # Default page caps the rows in memory/response; total reports the full count.
    assert len(body["transactions"]) == 200
    assert body["total"] == 250


def test_user_transactions_pagination_pages_cover_all(client, db_session):
    db_session.add(User(id="tx-user2", email="tx-user2@example.com", username="tx-user2"))
    db_session.commit()
    _seed_transactions(db_session, "tx-user2", 5)

    page1 = client.get("/v1/users/tx-user2/transactions?limit=2&offset=0", headers=_auth_headers("tx-user2")).json()
    page2 = client.get("/v1/users/tx-user2/transactions?limit=2&offset=2", headers=_auth_headers("tx-user2")).json()
    page3 = client.get("/v1/users/tx-user2/transactions?limit=2&offset=4", headers=_auth_headers("tx-user2")).json()
    assert len(page1["transactions"]) == 2
    assert len(page2["transactions"]) == 2
    assert len(page3["transactions"]) == 1
    ids = [t["id"] for t in page1["transactions"] + page2["transactions"] + page3["transactions"]]
    assert len(set(ids)) == 5
    assert page1["total"] == 5


def test_user_transactions_small_history_unchanged(client, db_session):
    """The common case: a user below the default limit still gets every row."""
    db_session.add(User(id="tx-user3", email="tx-user3@example.com", username="tx-user3"))
    db_session.commit()
    _seed_transactions(db_session, "tx-user3", 3)

    body = client.get("/v1/users/tx-user3/transactions", headers=_auth_headers("tx-user3")).json()
    assert len(body["transactions"]) == 3
    assert body["total"] == 3


def test_market_stats_aggregate_in_sql(db_session):
    service = MarketService(db_session)
    db_session.add(MarketOffer(provider="p1", capacity=4, price=Decimal("2.0"), status="open"))
    db_session.add(MarketOffer(provider="p2", capacity=6, price=Decimal("4.0"), status="open"))
    db_session.add(MarketOffer(provider="p3", capacity=10, price=Decimal("9.0"), status="closed"))
    db_session.commit()

    stats = service.get_stats()
    assert stats.totalOffers == 3
    assert stats.openCapacity == 10
    # Mean over the two open offers only — identical to the old python-loop result.
    assert stats.averagePrice == Decimal("3.0000")


def test_market_stats_no_open_offers(db_engine):
    with Session(db_engine) as session:
        service = MarketService(session)
        stats = service.get_stats()
        assert stats.totalOffers == 0
        assert stats.openCapacity == 0
        assert stats.averagePrice == Decimal("0.0")


def test_cross_chain_analytics_distribution_matches_sql_buckets(client, db_session):
    seed = [
        ("agent-a", 100.0, ReputationLevel.BEGINNER),  # 0.0-0.2
        ("agent-b", 200.0, ReputationLevel.INTERMEDIATE),  # 0.2-0.4 boundary inclusive-low
        ("agent-c", 350.0, ReputationLevel.INTERMEDIATE),  # 0.2-0.4
        ("agent-d", 550.0, ReputationLevel.ADVANCED),  # 0.4-0.6
        ("agent-e", 799.9, ReputationLevel.EXPERT),  # 0.6-0.8
        ("agent-f", 1000.0, ReputationLevel.MASTER),  # 0.8-1.0
    ]
    for agent_id, score, level in seed:
        db_session.add(AgentReputation(agent_id=agent_id, trust_score=score, reputation_level=level))
    db_session.commit()

    resp = client.get("/v1/reputation/cross-chain/analytics")
    assert resp.status_code == 200
    body = resp.json()
    distribution = body["reputation_distribution"]
    assert distribution["beginner"] == 1
    assert distribution["intermediate"] == 2
    assert distribution["advanced"] == 1
    assert distribution["expert"] == 1
    assert distribution["master"] == 1
    ranges = body["score_distribution"]
    assert ranges["0.0-0.2"] == 1
    assert ranges["0.2-0.4"] == 2
    assert ranges["0.4-0.6"] == 1
    assert ranges["0.6-0.8"] == 1
    assert ranges["0.8-1.0"] == 1
