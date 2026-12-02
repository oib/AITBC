"""MEM-LATENT-BOUNDS-1 (#3860): SDK agent bookkeeping lists grew without
bound — consumer pending_jobs only shrank on explicit cancel, provider
current_offers/job_history appended forever, and the dynamic-pricing loop
had no public off switch."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from unittest.mock import AsyncMock

import httpx
import pytest

from aitbc_agent.compute_consumer import ComputeConsumer, JobRequest
from aitbc_agent.compute_provider import ComputeProvider, JobExecution


class _FakeResponse:
    def __init__(self, status_code=200, payload=None):
        self.status_code = status_code
        self._payload = payload if payload is not None else {}
        self.text = json.dumps(self._payload)

    def json(self):
        return self._payload


class _FakeAsyncClient:
    calls: list[dict] = []
    responses: list[_FakeResponse | Exception] = []

    def __init__(self, *args, **kwargs):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return None

    async def post(self, url, **kwargs):
        type(self).calls.append({"method": "POST", "url": url, **kwargs})
        item = type(self).responses.pop(0) if type(self).responses else _FakeResponse(201, {"job_id": "j-x"})
        if isinstance(item, Exception):
            raise item
        return item

    async def get(self, url, **kwargs):
        type(self).calls.append({"method": "GET", "url": url, **kwargs})
        item = type(self).responses.pop(0) if type(self).responses else _FakeResponse(200, {})
        if isinstance(item, Exception):
            raise item
        return item


@pytest.fixture
def fake_httpx(monkeypatch):
    _FakeAsyncClient.calls = []
    _FakeAsyncClient.responses = []
    monkeypatch.setattr(httpx, "AsyncClient", _FakeAsyncClient)
    return _FakeAsyncClient


def _consumer() -> ComputeConsumer:
    return ComputeConsumer.create(
        name="c1",
        agent_type="consumer",
        capabilities={"compute_type": "inference"},
        coordinator_api_url="http://jobs:8203",
    )


def _provider() -> ComputeProvider:
    provider = ComputeProvider.create_provider(
        name="p",
        capabilities={"compute_type": "inference", "max_concurrent_jobs": 2},
        pricing_model={},
        job_executor=None,
    )
    provider.send_message = AsyncMock(return_value=True)  # type: ignore[method-assign]
    return provider


class TestConsumerBounds:
    async def test_pending_jobs_bounded(self, fake_httpx) -> None:
        consumer = _consumer()
        consumer._max_pending_jobs = 3
        for _ in range(6):
            job_id = await consumer.submit_job("infer", {"x": 1})
            assert job_id
        assert len(consumer.pending_jobs) == 3
        # Oldest dropped first — the three newest remain.
        assert consumer.pending_jobs[-1].job_id == "j-x"

    async def test_terminal_state_prunes_pending(self, fake_httpx) -> None:
        consumer = _consumer()
        consumer.pending_jobs.append(JobRequest(consumer_id="c1", job_type="t", job_id="job-term"))
        _FakeAsyncClient.responses.append(_FakeResponse(200, {"job_id": "job-term", "state": "COMPLETED"}))
        view = await consumer.get_job_status("job-term")
        assert view["state"] == "COMPLETED"
        assert consumer.pending_jobs == []

    async def test_nonterminal_state_keeps_pending(self, fake_httpx) -> None:
        consumer = _consumer()
        consumer.pending_jobs.append(JobRequest(consumer_id="c1", job_type="t", job_id="job-run"))
        _FakeAsyncClient.responses.append(_FakeResponse(200, {"job_id": "job-run", "state": "RUNNING"}))
        await consumer.get_job_status("job-run")
        assert len(consumer.pending_jobs) == 1


class TestProviderBounds:
    def test_job_history_bounded(self) -> None:
        provider = _provider()
        provider._max_job_history = 3
        for i in range(6):
            job = JobExecution(
                job_id=f"j{i}",
                consumer_id="c",
                start_time=datetime.now(UTC),
                expected_duration=timedelta(),
            )
            provider._finish_job(job)
        assert len(provider.job_history) == 3
        assert provider.job_history[-1].job_id == "j5"

    async def test_current_offers_bounded(self, monkeypatch) -> None:
        provider = _provider()
        provider._max_current_offers = 2
        provider._submit_to_market = AsyncMock(return_value="offer-1")  # type: ignore[method-assign]
        for _ in range(4):
            assert await provider.offer_resources(Decimal("1"), {}) is True
        assert len(provider.current_offers) == 2

    async def test_disable_dynamic_pricing_stops_loop(self) -> None:
        provider = _provider()
        assert await provider.enable_dynamic_pricing(Decimal("1"), adjustment_frequency="1s") is True
        assert provider._pricing_task is not None
        provider.disable_dynamic_pricing()
        assert provider.dynamic_pricing["enabled"] is False
        await asyncio.sleep(0.05)
        assert provider._pricing_task is None
        # Second call is a safe no-op.
        provider.disable_dynamic_pricing()

    async def test_shutdown_fails_running_jobs(self) -> None:
        provider = _provider()
        job = JobExecution(
            job_id="j-run",
            consumer_id="c",
            start_time=datetime.now(UTC),
            expected_duration=timedelta(hours=1),
        )
        provider.active_jobs.append(job)
        await provider.shutdown()
        assert job.status == "failed"
        assert provider.job_history[-1] is job
        assert provider.active_jobs == []
        # market_client.close is idempotent-safe to call again via shutdown.
        await provider.shutdown()
