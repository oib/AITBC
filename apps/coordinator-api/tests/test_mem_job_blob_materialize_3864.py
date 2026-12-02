"""#3864 MEM-JOB-BLOB-MATERIALIZE-1: Job blob JSON columns must not be
materialized by the reputation derivation or the job list endpoints.

``Job`` carries megabyte-class JSON columns (``payload`` — caller-controlled
up to the 10 MiB body cap — ``result``, ``receipt``, ``constraints``,
``energy_quote_snapshot``). Two call sites used to drag them into memory:

- ``ProviderSubscoreService.derive`` loaded up to ``_MAX_PROVIDER_JOBS``
  full ``Job`` rows per ``GET /v1/reputation/provider/{key}/subscores``
  although the formulas read only state/timestamps/payment linkage plus
  ``payload["type"]``.
- ``GET /v1/jobs``, ``GET /v1/jobs/history`` (and the miner list/earnings
  paths) returned full ``JobView`` rows including ``payload``/``result``.

These tests pin both halves: SQL capture proves the blob columns stay in
the database, and the response contract proves list views carry only the
narrowed ``payload`` (``type``/``model`` scalars) with ``result`` omitted —
while the detail endpoint ``GET /v1/jobs/{id}`` still returns everything.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta

import pytest
from aitbc.auth import create_access_token
from fastapi.testclient import TestClient
from sqlalchemy import event

from coordinator_api.contexts.infrastructure.domain import Job, Miner
from coordinator_api.contexts.infrastructure.services.jobs import JobService
from coordinator_api.contexts.reputation.services.reputation_derivation import ProviderSubscoreService
from coordinator_api.schemas import JobCreate

pytestmark = pytest.mark.unit

BASE = "/v1"

# The five megabyte-class Job JSON columns (#3864). The fixed queries still
# *extract* a handful of scalars out of these documents in SQL
# (``payload["type"]``/``["model"]`` for list views, receipt/constraints
# view fields), so the column names legitimately appear inside
# JSON_EXTRACT / ``->>`` expressions — what must never appear is the bare
# column in the SELECT list.
_JOB_BLOB_COLUMNS = ("payload", "result", "receipt", "constraints", "energy_quote_snapshot")

_BLOB_COLUMN_RE = re.compile(r"\bjob\.(" + "|".join(_JOB_BLOB_COLUMNS) + r")\b")


def _headers(sub: str = "client-1", role: str = "client") -> dict[str, str]:
    return {"Authorization": f"Bearer {create_access_token(sub, role)}"}


def _job_select_statements(statements: list[str]) -> list[str]:
    """SELECTs against the ``job`` table only (``job_payment`` etc. excluded)."""
    return [s for s in statements if re.search(r"\bFROM\s+job\b", s)]


def _assert_no_blob_columns(statements: list[str]) -> None:
    job_selects = _job_select_statements(statements)
    assert job_selects, "expected at least one SELECT against the job table"
    for stmt in job_selects:
        # Blank out every sanctioned scalar extraction (SQLite JSON_EXTRACT
        # and the PostgreSQL ->> form) before checking for bare columns.
        residual = stmt
        for col in _JOB_BLOB_COLUMNS:
            residual = residual.replace(f"JSON_EXTRACT(job.{col},", "").replace(f"job.{col} ->>", "")
        for col in _JOB_BLOB_COLUMNS:
            assert not re.search(rf"\bjob\.{col}\b", residual), f"blob column job.{col} selected:\n{stmt}"


@pytest.fixture
def captured_sql(db_engine):
    """Collect every statement executed on the test engine."""
    statements: list[str] = []

    def _capture(conn, cursor, statement, parameters, context, executemany):
        statements.append(statement)

    event.listen(db_engine, "before_cursor_execute", _capture)
    yield statements
    event.remove(db_engine, "before_cursor_execute", _capture)


def _seed_reputation_provider(db_session) -> str:
    """One miner + enough completed jobs with blob-heavy rows."""
    now = datetime.now(UTC)
    db_session.add(Miner(id="prov-3864", status="ONLINE", last_heartbeat=now))
    for i in range(12):
        db_session.add(
            Job(
                id=f"job-3864-{i}",
                client_id="client1",
                state="COMPLETED",
                payload={"type": "inference", "prompt": "x" * 5000, "model": "m1"},
                constraints={"auto_reinvest_pct": 5, "blob": "c" * 5000},
                assigned_miner_id="prov-3864",
                provider_address="0x" + "a1" * 20,
                started_at=now - timedelta(seconds=30),
                completed_at=now,
                result={"output": "r" * 5000},
                receipt={"zk_status": "ok", "blob": "e" * 5000},
                energy_quote_snapshot={"blob": "q" * 5000},
            )
        )
    db_session.commit()
    return "prov-3864"


class TestReputationDerivationProjection:
    def test_subscores_query_excludes_blob_columns(self, db_session, db_engine, captured_sql) -> None:
        key = _seed_reputation_provider(db_session)
        captured_sql.clear()

        result = ProviderSubscoreService(db_session).derive(key)

        # Sanity: the derivation still evaluated the seeded jobs.
        assert result["jobs_evaluated"] == 12
        _assert_no_blob_columns(captured_sql)

    def test_subscores_still_compute_from_projection(self, db_session) -> None:
        key = _seed_reputation_provider(db_session)
        result = ProviderSubscoreService(db_session).derive(key)
        # exec_time exercises the payload["type"] extraction (inference, not
        # gpu_compute) and the timestamp columns.
        assert result["subscores"]["exec_time"]["samples"] == 12
        assert result["subscores"]["success_rate"]["samples"] == 12


class TestJobListBlobNarrowing:
    def _seed_list_job(self, db_session, job_service: JobService) -> Job:
        job = job_service.create_job(
            "client1",
            JobCreate(
                payload={"type": "inference", "model": "m-x", "blob": "B" * 8000},
                ttl_seconds=300,
            ),
        )
        job.state = "COMPLETED"
        job.result = {"output": "R" * 8000}
        job.receipt = {"zk_status": "ok", "zk_proof": {"circuit_hash": "abc"}, "reinvest_status": "done"}
        job.constraints = {"auto_reinvest_pct": 5, "blob": "C" * 8000}
        db_session.add(job)
        db_session.commit()
        db_session.refresh(job)
        return job

    def test_list_queries_exclude_blob_columns(self, db_session, db_engine, captured_sql, client: TestClient) -> None:
        job_service = JobService(db_session)
        self._seed_list_job(db_session, job_service)
        captured_sql.clear()

        resp = client.get(f"{BASE}/jobs", headers=_headers("client1"))
        assert resp.status_code == 200
        resp = client.get(f"{BASE}/jobs/history", headers=_headers("client1"))
        assert resp.status_code == 200

        _assert_no_blob_columns(captured_sql)

    def test_list_views_narrow_payload_and_omit_result(self, db_session, client: TestClient) -> None:
        job_service = JobService(db_session)
        job = self._seed_list_job(db_session, job_service)

        for path in (f"{BASE}/jobs", f"{BASE}/jobs/history"):
            resp = client.get(path, headers=_headers("client1"))
            assert resp.status_code == 200, resp.text
            items = resp.json()["items"]
            assert len(items) == 1
            item = items[0]
            # payload keeps only the extracted type/model scalars — the
            # caller-controlled blob body never reaches the list response.
            assert item["payload"] == {"type": "inference", "model": "m-x"}
            assert "blob" not in (item["payload"] or {})
            # result is omitted entirely on list views.
            assert item["result"] is None
            # receipt/constraints scalars the view still surfaces survive.
            assert item["zk_status"] == "ok"
            assert item["zk_proof_id"] == "abc"
            assert item["reinvest_status"] == "done"
            assert item["auto_reinvest_pct"] is not None

        # The detail endpoint is untouched: full payload and result.
        detail = client.get(f"{BASE}/jobs/{job.id}", headers=_headers("client1"))
        assert detail.status_code == 200, detail.text
        body = detail.json()
        assert body["payload"]["blob"] == "B" * 8000
        assert body["result"] == {"output": "R" * 8000}
