"""#3218 pins: POST /v1/match must not burn job_id on a 400.

Requirements are validated and candidates selected BEFORE the first
write, and request + results commit in one transaction — previously the
MatchRequest committed first, so a 400 (or any later failure) wedged the
job_id behind the replay path with no MatchResult row ever written, and
an anonymous caller could pre-claim any job_id.
"""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from poolhub.app import deps
from poolhub.app.routers.match import router as match_router
from poolhub.models import Base, MatchRequest, MatchResult, Miner


class FakeRedis:
    """Minimal async Redis stand-in for the match fan-out paths."""

    def __init__(self) -> None:
        self.lists: dict[str, list[str]] = {}
        self.published: list[tuple[str, str]] = []
        self.expirations: dict[str, int] = {}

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
        self.expirations[key] = ttl
        return True

    async def publish(self, channel: str, message: str) -> int:
        self.published.append((channel, message))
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
def client(session, monkeypatch):
    redis = FakeRedis()
    app = FastAPI()
    app.include_router(match_router, prefix="/v1")
    app.dependency_overrides[deps.db_session_dep] = lambda: session
    app.dependency_overrides[deps.redis_dep] = lambda: redis
    monkeypatch.setattr(deps, "get_session", lambda: session, raising=False)
    yield TestClient(app, raise_server_exceptions=False), redis
    app.dependency_overrides.clear()


def _miner() -> Miner:
    return Miner(
        miner_id="miner-1",
        api_key_hash="x" * 64,
        addr="/ip4/127.0.0.1/tcp/9000",
        proto="tcp",
        gpu_vram_gb=24.0,
        gpu_name="RTX 4090",
        cpu_cores=16,
        ram_gb=64.0,
        max_parallel=4,
        base_price=Decimal("0.01"),
        wallet_address="0x" + "ab" * 20,
        last_seen_at=datetime.now(UTC),
        capabilities=["llm"],
    )


@pytest.mark.asyncio
async def test_400_does_not_burn_job_id(session, client):
    """The audit repro: a 400 on requirements must leave job_id unclaimed —
    the retry with valid requirements writes request AND results."""
    http, _redis = client
    await session.merge(_miner())
    await session.commit()

    bad = http.post(
        "/v1/match",
        json={"job_id": "job-wedge", "requirements": {"capabilities_any": "not-a-list"}},
    )
    assert bad.status_code == 400

    # Nothing was written — job_id is not burned.
    assert (
        await session.execute(select(func.count()).select_from(MatchRequest).where(MatchRequest.job_id == "job-wedge"))
    ).scalar_one() == 0

    good = http.post("/v1/match", json={"job_id": "job-wedge", "requirements": {"capabilities_any": ["llm"]}})
    assert good.status_code == 200
    assert good.json()["candidates"][0]["miner_id"] == "miner-1"

    assert (
        await session.execute(select(func.count()).select_from(MatchRequest).where(MatchRequest.job_id == "job-wedge"))
    ).scalar_one() == 1
    results = (
        (await session.execute(select(MatchResult).join(MatchRequest).where(MatchRequest.job_id == "job-wedge")))
        .scalars()
        .all()
    )
    assert len(results) == 1
    assert results[0].miner_id == "miner-1"


@pytest.mark.asyncio
async def test_replay_after_success_writes_no_duplicates(session, client):
    """A retry of a COMPLETED job_id still replays without new rows (#1553
    preserved)."""
    http, _redis = client
    await session.merge(_miner())
    await session.commit()

    payload = {"job_id": "job-ok", "requirements": {}}
    assert http.post("/v1/match", json=payload).status_code == 200
    assert http.post("/v1/match", json=payload).status_code == 200

    assert (
        await session.execute(select(func.count()).select_from(MatchRequest).where(MatchRequest.job_id == "job-ok"))
    ).scalar_one() == 1
    assert (
        await session.execute(
            select(func.count()).select_from(MatchResult).join(MatchRequest).where(MatchRequest.job_id == "job-ok")
        )
    ).scalar_one() == 1
