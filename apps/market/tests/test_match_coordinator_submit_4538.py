"""Regression tests — #4538: the match/hire leg must reach the coordinator.

Before the fix the market posted to ``{agent_coordinator_url}/tasks/submit``
while the agent-coordinator mounts every router under ``/v1`` — the submit
always 404s and the hire/execute leg could never reach execution. And even
with the right path the call carried no credential, which the coordinator's
default ``AGENT_MSG_SIGNATURE_MODE=enforce`` rejects with 401.
"""

from __future__ import annotations

import sys
from contextlib import asynccontextmanager
from decimal import Decimal
from pathlib import Path
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

from aitbc_shared import MarketOffer
from market_service.config import settings
from market_service.services import matching_service
from market_service.services.matching_service import MatchingService
from market_service.storage import engine

pytestmark = pytest.mark.asyncio


@asynccontextmanager
async def _prod_session():
    async with AsyncSession(engine, expire_on_commit=False) as session:
        yield session


def _mock_client() -> Mock:
    resp = Mock()
    resp.raise_for_status = Mock()
    resp.json.return_value = {"task_id": "t1", "escrow_id": "e1", "job_id": "j1"}
    client = Mock()
    client.is_closed = False
    client.post = AsyncMock(return_value=resp)
    return client


async def _seed_offer(session) -> str:
    region = f"m4538_{uuid4().hex[:8]}"
    session.add(
        MarketOffer(
            id=f"offer_{region}",
            provider="0x4A5b3bf95aa06072c568Cfcb7392b4e86608B5D2",
            status="available",
            capacity=4,
            price_per_hour=Decimal("1.5"),
            region=region,
        )
    )
    await session.commit()
    return region


async def _run_match(session, monkeypatch, *, url: str, key: str | None) -> Mock:
    region = await _seed_offer(session)
    svc = MatchingService(session)
    client = _mock_client()
    svc._http_client = client
    monkeypatch.setattr(settings, "agent_coordinator_url", url, raising=False)
    monkeypatch.setattr(settings, "agent_coordinator_api_key", key, raising=False)
    out = await svc.match_and_assign({}, preferred_region=region)
    assert out["status"] == "matched", out
    return client


async def test_submit_posts_to_v1_path(monkeypatch):
    """The coordinator mounts tasks under /v1 — the submit must target it."""
    async with _prod_session() as session:
        client = await _run_match(session, monkeypatch, url="http://localhost:8107", key=None)
    args, kwargs = client.post.call_args
    assert args[0] == "http://localhost:8107/v1/tasks/submit"


async def test_submit_url_not_doubled_when_base_carries_v1(monkeypatch):
    """A configured base already ending in /v1 must not get the prefix twice."""
    async with _prod_session() as session:
        client = await _run_match(session, monkeypatch, url="http://localhost:8107/v1/", key=None)
    args, kwargs = client.post.call_args
    assert args[0] == "http://localhost:8107/v1/tasks/submit"


async def test_submit_carries_operator_key_when_configured(monkeypatch):
    """enforce-mode coordinators need a principal — X-Api-Key must be sent."""
    async with _prod_session() as session:
        client = await _run_match(session, monkeypatch, url="http://localhost:8107", key="test-coord-key")
    args, kwargs = client.post.call_args
    assert kwargs["headers"] == {"X-Api-Key": "test-coord-key"}


async def test_submit_without_key_sends_no_credential(monkeypatch):
    """With no key configured (auth-disabled coordinator) no header is added."""
    async with _prod_session() as session:
        client = await _run_match(session, monkeypatch, url="http://localhost:8107", key=None)
    args, kwargs = client.post.call_args
    assert kwargs["headers"] == {}


async def test_url_helper_units():
    assert matching_service._coordinator_submit_url().endswith("/v1/tasks/submit")
