"""#3265 — ComputeConsumer cancel_job must really cancel; jobs go to coordinator-api.

Before this change ``cancel_job`` returned True without sending anything and
``__aexit__`` "cancelled" pending jobs the same way — submitted jobs kept
running and kept their payment. ``submit_job``/``get_job_status`` also posted
to ``coordinator_url`` (agent-coordinator, :8107) where ``/v1/jobs`` does not
exist; only coordinator-api (:8203) serves it. ``__aexit__`` never closed the
HTTP client and ``api_key`` was dropped.
"""

import json
from decimal import Decimal

import httpx
import pytest

from aitbc_agent.compute_consumer import ComputeConsumer, JobRequest


class _FakeResponse:
    def __init__(self, status_code=200, payload=None):
        self.status_code = status_code
        self._payload = payload if payload is not None else {}
        self.text = json.dumps(self._payload)

    def json(self):
        return self._payload


class _FakeAsyncClient:
    """Records requests; returns queued responses."""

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
        item = type(self).responses.pop(0) if type(self).responses else _FakeResponse(200, {"job_id": "j1"})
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


@pytest.fixture
def consumer():
    return ComputeConsumer.create(
        name="c1",
        agent_type="consumer",
        capabilities={"compute_type": "inference"},
        coordinator_url="http://registry:8107",
        coordinator_api_url="http://jobs:8203",
        auth_token="tok",
    )


@pytest.mark.asyncio
async def test_cancel_job_posts_to_coordinator_api(consumer, fake_httpx):
    job = JobRequest(consumer_id="c1", job_type="t", job_id="job-1")
    consumer.pending_jobs.append(job)
    ok = await consumer.cancel_job("job-1")
    assert ok is True
    call = fake_httpx.calls[-1]
    assert call["method"] == "POST"
    assert call["url"] == "http://jobs:8203/v1/jobs/job-1/cancel"
    assert call["headers"]["Authorization"] == "Bearer tok"
    # cancelled job leaves pending_jobs — __aexit__ won't re-cancel it
    assert consumer.pending_jobs == []


@pytest.mark.asyncio
@pytest.mark.parametrize("code", [404, 409, 500])
async def test_cancel_job_non_200_returns_false(consumer, fake_httpx, code):
    fake_httpx.responses = [_FakeResponse(code)]
    assert await consumer.cancel_job("job-x") is False


@pytest.mark.asyncio
async def test_cancel_job_transport_error_returns_false(consumer, fake_httpx):
    fake_httpx.responses = [httpx.ConnectError("down")]
    assert await consumer.cancel_job("job-x") is False


@pytest.mark.asyncio
async def test_submit_job_uses_coordinator_api_url(consumer, fake_httpx):
    fake_httpx.responses = [_FakeResponse(201, {"job_id": "job-9"})]
    job_id = await consumer.submit_job("inference", {"x": 1}, max_price=Decimal("5"))
    assert job_id == "job-9"
    call = fake_httpx.calls[-1]
    # jobs API, not the agent registry at coordinator_url
    assert call["url"] == "http://jobs:8203/v1/jobs"
    assert "8107" not in call["url"]
    assert call["json"]["payment_amount"] == "5"


@pytest.mark.asyncio
async def test_get_job_status_uses_coordinator_api_url(consumer, fake_httpx):
    fake_httpx.responses = [_FakeResponse(200, {"job_id": "j", "state": "running"})]
    await consumer.get_job_status("j")
    assert fake_httpx.calls[-1]["url"] == "http://jobs:8203/v1/jobs/j"


def test_default_coordinator_api_url(monkeypatch):
    monkeypatch.delenv("COORDINATOR_API_URL", raising=False)
    c = ComputeConsumer.create(name="c", agent_type="t", capabilities={})
    assert c.coordinator_api_url == "http://127.0.0.1:8203"
    # registry URL is a different service and stays on its own default
    assert c.coordinator_url == "http://localhost:8107"


def test_coordinator_api_url_env_and_explicit(monkeypatch):
    monkeypatch.setenv("COORDINATOR_API_URL", "http://env-jobs:9999")
    c = ComputeConsumer.create(name="c", agent_type="t", capabilities={})
    assert c.coordinator_api_url == "http://env-jobs:9999"
    c2 = ComputeConsumer.create(name="c", agent_type="t", capabilities={}, coordinator_api_url="http://explicit:1/")
    assert c2.coordinator_api_url == "http://explicit:1"


def test_api_key_reaches_http_client():
    c = ComputeConsumer.create(name="c", agent_type="t", capabilities={}, api_key="sekret")
    assert c.http_client.headers.get("X-API-Key") == "sekret"


@pytest.mark.asyncio
async def test_aexit_cancels_pending_and_closes_client(consumer, fake_httpx, monkeypatch):
    consumer.pending_jobs.append(JobRequest(consumer_id="c1", job_type="t", job_id="job-7"))
    closed = []

    async def _close():
        closed.append(True)

    monkeypatch.setattr(consumer.http_client, "close", _close)
    await consumer.__aexit__(None, None, None)
    assert fake_httpx.calls[-1]["url"] == "http://jobs:8203/v1/jobs/job-7/cancel"
    assert closed == [True]
    assert consumer.pending_jobs == []


def test_job_request_max_price_is_total_not_rate():
    job = JobRequest(consumer_id="c", job_type="t", max_price=Decimal("42"))
    assert job.max_price == Decimal("42")
    assert not hasattr(job, "max_price_per_hour")
