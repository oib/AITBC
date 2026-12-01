"""#3397: task_id must be a bounded safe string at submit, and the chain
escrow client must URL-quote the job id in RPC paths.

Unfixed, an int/dict task_id was str()-coerced into the dedup tombstone
(split across restart) or surfaced as a misleading 502, and a crafted id
like ``J/refund?`` turned a release POST into a refund of job ``J``.
"""

from __future__ import annotations

import os
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

os.environ.setdefault("SECRET_KEY", "test-secret-key")

pytest.importorskip("fastapi", reason="agent-coordinator app dependencies not installed")

from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from aitbc.crypto.payment_escrow import PaymentEscrow  # noqa: E402

from agent_app.config import settings  # noqa: E402
from agent_app.routers import tasks as tasks_router  # noqa: E402
from agent_app.services.chain_escrow import ChainEscrowClient  # noqa: E402


@pytest.fixture
def client(monkeypatch):
    fake_state = MagicMock()
    fake_state.task_distributor = MagicMock()
    fake_state.task_distributor.submit_task = AsyncMock(return_value=True)
    fake_state.payment_escrow = PaymentEscrow()
    fake_state.escrow_rpc = MagicMock()
    app = FastAPI()
    app.include_router(tasks_router.router, prefix="/v1")
    monkeypatch.setattr(tasks_router, "state", fake_state)
    monkeypatch.setattr(settings, "agent_msg_signature_mode", "disabled")
    monkeypatch.setattr(settings, "task_payment_escrow_enabled", True)
    return TestClient(app), fake_state


def _submit(client, task_id):
    return client.post("/v1/tasks/submit", json={"task_data": {"task_id": task_id, "task_type": "t"}})


# --- submit-side validation -------------------------------------------------


def test_unpaid_dict_task_id_rejected(client):
    """A dict id used to str()-coerce into the tombstone and 502 downstream."""
    test_client, fake_state = client
    resp = _submit(test_client, {"a": 1})
    assert resp.status_code == 400
    fake_state.task_distributor.submit_task.assert_not_awaited()


def test_unpaid_int_task_id_rejected(client):
    test_client, fake_state = client
    resp = _submit(test_client, 777)
    assert resp.status_code == 400
    fake_state.task_distributor.submit_task.assert_not_awaited()


def test_unpaid_task_id_with_path_chars_rejected(client):
    """``J/refund?`` must never be a storable id — it aimed release at refund."""
    test_client, fake_state = client
    for bad in ("J/refund?", "a/b", "x?y=1", "a b", "a#b"):
        resp = _submit(test_client, bad)
        assert resp.status_code == 400, bad
    fake_state.task_distributor.submit_task.assert_not_awaited()


def test_unpaid_task_id_over_length_rejected(client):
    test_client, fake_state = client
    resp = _submit(test_client, "a" * 129)
    assert resp.status_code == 400


def test_unpaid_valid_task_id_still_accepted(client):
    """Guard (passes fixed and unfixed): legacy free-form ids keep working."""
    test_client, _ = client
    resp = _submit(test_client, "caller-chosen-1.2_x")
    assert resp.status_code == 200, resp.text
    assert resp.json()["task_id"] == "caller-chosen-1.2_x"


# --- chain client path quoting ----------------------------------------------


def _capture_client(handler):
    return ChainEscrowClient("http://escrow.test", transport=httpx.MockTransport(handler))


def test_release_quotes_job_id_path_segment():
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.raw_path.decode())
        return httpx.Response(200, json={"tx_hash": "0x" + "ab" * 32})

    client = _capture_client(handler)
    client.release("J/refund?")
    assert seen == ["/rpc/escrow/J%2Frefund%3F/release"]


def test_refund_quotes_job_id_path_segment():
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.raw_path.decode())
        return httpx.Response(200, json={"refund_tx_hash": "0x" + "cd" * 32})

    client = _capture_client(handler)
    client.refund("J/release?", reason="timeout")
    assert seen == ["/rpc/escrow/J%2Frelease%3F/refund"]


def test_get_escrow_record_quotes_job_id_path_segment():
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.raw_path.decode())
        return httpx.Response(404, json={})

    client = _capture_client(handler)
    assert client.get_escrow_record("a/b?c") is None
    assert seen == ["/rpc/escrow/a%2Fb%3Fc"]
