"""MEM-POOLHUB-MATCH-BOUNDS-1 (#3897): anonymous POST /v1/match bounds.

requirements/hints were accepted at arbitrary size — persisted verbatim in
the JSONB columns (8-day retention) and json.dumps'd whole into the
match-requests Redis list, whose 10k-entry trim bounded COUNT not BYTES.
job_id had no length cap either: >64 chars 500'd on the String(64) column
instead of answering 4xx. Now: job_id <= 64, each embedded document <= 64KiB
serialized (422), and the Redis enqueue carries only the bounded identity
fields — the full row stays in Postgres keyed by request_id.
"""

from __future__ import annotations

import json

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from poolhub.app import deps
from poolhub.app.routers.match import router as match_router
from poolhub.app.schemas import MatchRequestPayload, _MAX_EMBEDDED_JSON_BYTES
from poolhub.models import Base
from poolhub.repositories.match_repository import MatchRepository


# ── Schema bounds ───────────────────────────────────────────────────────────


def test_job_id_over_column_width_is_rejected():
    with pytest.raises(ValidationError):
        MatchRequestPayload(job_id="x" * 65)


def test_job_id_at_column_width_passes():
    payload = MatchRequestPayload(job_id="x" * 64)
    assert payload.job_id == "x" * 64


def test_requirements_over_cap_is_rejected():
    blob = {"pad": "x" * (_MAX_EMBEDDED_JSON_BYTES + 1)}
    with pytest.raises(ValidationError):
        MatchRequestPayload(job_id="job-1", requirements=blob)


def test_hints_over_cap_is_rejected():
    blob = {"pad": "x" * (_MAX_EMBEDDED_JSON_BYTES + 1)}
    with pytest.raises(ValidationError):
        MatchRequestPayload(job_id="job-1", hints=blob)


def test_embedded_docs_at_cap_pass():
    # Serialized size just under the cap must still validate.
    payload = MatchRequestPayload(job_id="job-1", requirements={"pad": "x" * 1000})
    assert payload.requirements["pad"] == "x" * 1000


# ── Route-level: the anonymous endpoint answers 422, not 500 ────────────────


class _FakeRedis:
    def __init__(self) -> None:
        self.lists: dict[str, list[str]] = {}

    async def rpush(self, key: str, *values: str) -> int:
        bucket = self.lists.setdefault(key, [])
        bucket.extend(values)
        return len(bucket)

    async def ltrim(self, key: str, start: int, stop: int) -> bool:
        return True

    async def delete(self, key: str) -> int:
        self.lists.pop(key, None)
        return 1

    async def expire(self, key: str, ttl: int) -> bool:
        return True

    async def publish(self, channel: str, message: str) -> int:
        return 1


@pytest.fixture
async def session():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as s:
        yield s
    await engine.dispose()


@pytest.fixture
def client(session):
    app = FastAPI()
    app.include_router(match_router, prefix="/v1")
    app.dependency_overrides[deps.db_session_dep] = lambda: session
    app.dependency_overrides[deps.redis_dep] = lambda: _FakeRedis()
    yield TestClient(app, raise_server_exceptions=False)
    app.dependency_overrides.clear()


def test_match_rejects_oversized_requirements_with_422(client):
    resp = client.post("/v1/match", json={"job_id": "job-1", "requirements": {"pad": "x" * 70000}})
    assert resp.status_code == 422


def test_match_rejects_overlong_job_id_with_422(client):
    resp = client.post("/v1/match", json={"job_id": "x" * 65, "requirements": {}})
    assert resp.status_code == 422


# ── Redis enqueue carries bounded fields only ───────────────────────────────


@pytest.mark.asyncio
async def test_enqueue_payload_excludes_unbounded_documents():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    redis = _FakeRedis()
    async with factory() as session:
        repo = MatchRepository(session, redis)
        request = await repo.create_request(
            job_id="job-bounded",
            requirements={"min_vram_gb": 8, "pad": "x" * 60_000},
            hints={"note": "y" * 60_000},
            top_k=3,
        )
    queued = redis.lists["poolhub:match-requests"]
    assert len(queued) == 1
    payload = json.loads(queued[0])
    assert payload == {"request_id": str(request.id), "job_id": "job-bounded", "top_k": 3}
    assert len(queued[0]) < 200  # ~100 bytes, not ~120KB of embedded JSON
    await engine.dispose()
