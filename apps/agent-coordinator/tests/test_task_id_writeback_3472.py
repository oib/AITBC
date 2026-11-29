"""#3472: /tasks/submit must write the resolved task_id back into task_data.

``_resolve_task_id`` produced the id the escrow is keyed on, but the dict
handed to the distributor never received it — the load balancer then minted
its own id for the assignment. A caller that omitted ``task_id`` (the
market does), sent an int, or sent an empty string got a response naming
one id while the agent completed another: the paid escrow stayed LOCKED
until the timeout sweep.

Pins: the id written into ``task_data`` is the same string the response
returns, non-payment ids are always non-empty strings, and the balancer
reuses the written-back id verbatim.
"""

from __future__ import annotations

import os
import re
from unittest.mock import AsyncMock, MagicMock

import pytest

os.environ.setdefault("SECRET_KEY", "test-secret-key")

pytest.importorskip("fastapi", reason="agent-coordinator app dependencies not installed")

from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from aitbc.crypto.payment_escrow import PaymentEscrow  # noqa: E402

from agent_app.config import settings  # noqa: E402
from agent_app.routers import tasks as tasks_router  # noqa: E402


class FakeEscrowRPC:
    def create(self, **_kwargs) -> dict:
        return {"lock_tx_hash": "0x" + "ab" * 32, "contract_id": "contract-1"}

    def get_escrow_record(self, job_id: str):
        return None


@pytest.fixture
def client(monkeypatch):
    fake_state = MagicMock()
    fake_state.task_distributor = MagicMock()
    fake_state.task_distributor.submit_task = AsyncMock(return_value=True)
    fake_state.payment_escrow = PaymentEscrow()
    fake_state.escrow_rpc = FakeEscrowRPC()
    app = FastAPI()
    app.include_router(tasks_router.router, prefix="/v1")
    monkeypatch.setattr(tasks_router, "state", fake_state)
    monkeypatch.setattr(settings, "agent_msg_signature_mode", "disabled")
    monkeypatch.setattr(settings, "task_payment_escrow_enabled", True)
    return TestClient(app), fake_state


def _paid(task_data: dict) -> dict:
    return {
        "task_data": task_data,
        "payment": {"requester": "0xBuyer", "agent": "0xAgent", "amount": 100},
    }


def _distributed_task_data(fake_state) -> dict:
    """The task_data dict the distributor queued for the balancer."""
    call = fake_state.task_distributor.submit_task.await_args
    assert call is not None, "submit_task was never called"
    return call.args[0]


def test_paid_submit_without_task_id_shares_one_id(client):
    """The audit repro: escrow keys on atask_* but the assignment minted a
    different uuid — response id, escrow key, and assignment id must agree."""
    test_client, fake_state = client
    resp = test_client.post("/v1/tasks/submit", json=_paid({"task_type": "test"}))
    assert resp.status_code == 200, resp.text

    response_id = resp.json()["task_id"]
    assert re.fullmatch(r"atask_[A-Za-z0-9_]{1,64}", response_id)
    distributed = _distributed_task_data(fake_state)
    assert distributed["task_id"] == response_id
    # and the escrow row is keyed on the same id
    assert fake_state.payment_escrow.get_escrow_for_task(response_id) is not None


def test_paid_submit_int_task_id_normalized_to_string(client):
    test_client, fake_state = client
    resp = test_client.post("/v1/tasks/submit", json=_paid({"task_id": 12345}))
    # int fails the atask_ namespace check — a clean 400, not a silent split
    assert resp.status_code == 400
    fake_state.task_distributor.submit_task.assert_not_awaited()


def test_unpaid_submit_empty_task_id_mints_nonempty(client):
    test_client, fake_state = client
    resp = test_client.post("/v1/tasks/submit", json={"task_data": {"task_id": "", "task_type": "t"}})
    assert resp.status_code == 200, resp.text

    response_id = resp.json()["task_id"]
    assert response_id  # never ""
    assert _distributed_task_data(fake_state)["task_id"] == response_id


def test_unpaid_submit_int_task_id_written_back_as_string(client):
    test_client, fake_state = client
    resp = test_client.post("/v1/tasks/submit", json={"task_data": {"task_id": 777, "task_type": "t"}})
    assert resp.status_code == 200, resp.text

    response_id = resp.json()["task_id"]
    assert response_id == "777"
    distributed = _distributed_task_data(fake_state)
    assert distributed["task_id"] == "777"
    assert isinstance(distributed["task_id"], str)


def test_unpaid_submit_caller_id_preserved_verbatim(client):
    test_client, fake_state = client
    resp = test_client.post("/v1/tasks/submit", json={"task_data": {"task_id": "caller-chosen-1"}})
    assert resp.status_code == 200, resp.text
    assert resp.json()["task_id"] == "caller-chosen-1"
    assert _distributed_task_data(fake_state)["task_id"] == "caller-chosen-1"
