"""#3468: TaskPayment amount/fee bounds.

``fee`` accepted any integer — including negatives and absurd magnitudes —
and ``amount`` had no API-level ceiling; both persisted onto the escrow row
and were echoed by the escrow-read routes. The model now enforces
``amount: (0, MAX_AIT*UNITS_PER_AIT]`` and ``fee: [0, MAX_AIT*UNITS_PER_AIT]``
next to the #2866 ``timeout_seconds`` bounds, so bad values die as 422 at
the edge.
"""

from __future__ import annotations

import os
from unittest.mock import AsyncMock, MagicMock

import pytest
from pydantic import ValidationError

os.environ.setdefault("SECRET_KEY", "test-secret-key")

pytest.importorskip("fastapi", reason="agent-coordinator app dependencies not installed")

from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from agent_app import state  # noqa: E402
from agent_app.models import TaskPayment  # noqa: E402
from agent_app.routers import tasks as tasks_router  # noqa: E402
from aitbc.utils.units import MAX_AIT, UNITS_PER_AIT  # noqa: E402

MAX_UNITS = int(MAX_AIT * UNITS_PER_AIT)


def _payment(**overrides) -> TaskPayment:
    kwargs = {"amount": 100, "requester": "0xB", "agent": "0xA"}
    kwargs.update(overrides)
    return TaskPayment(**kwargs)


class TestTaskPaymentBounds:
    @pytest.mark.parametrize("bad", [0, -1, -(10**18)])
    def test_amount_must_be_positive(self, bad: int) -> None:
        with pytest.raises(ValidationError):
            _payment(amount=bad)

    def test_amount_over_cap_rejected(self) -> None:
        with pytest.raises(ValidationError):
            _payment(amount=MAX_UNITS + 1)

    def test_amount_at_cap_accepted(self) -> None:
        assert _payment(amount=MAX_UNITS).amount == MAX_UNITS

    @pytest.mark.parametrize("bad", [-1, -(10**18), MAX_UNITS + 1])
    def test_fee_bounded(self, bad: int) -> None:
        with pytest.raises(ValidationError):
            _payment(fee=bad)

    def test_fee_zero_and_positive_accepted(self) -> None:
        assert _payment(fee=0).fee == 0
        assert _payment(fee=360_000).fee == 360_000


@pytest.fixture
def submit_client(monkeypatch):
    state.task_distributor = MagicMock()
    state.task_distributor.submit_task = AsyncMock(return_value=True)
    state.payment_escrow = None
    state.escrow_rpc = None
    state.agent_registry = MagicMock()
    state.agent_registry.get_agent_by_id = lambda _aid: None
    state.load_balancer = MagicMock()
    monkeypatch.setattr(tasks_router.settings, "agent_msg_signature_mode", "disabled")
    monkeypatch.setattr(tasks_router.settings, "task_payment_escrow_enabled", False)
    app = FastAPI()
    app.include_router(tasks_router.router, prefix="/v1")
    monkeypatch.setattr(tasks_router, "state", state)
    yield TestClient(app)
    state.task_distributor = None
    state.payment_escrow = None
    state.escrow_rpc = None
    state.agent_registry = None
    state.load_balancer = None


class TestSubmitRouteBounds:
    def test_negative_fee_is_422(self, submit_client) -> None:
        resp = submit_client.post(
            "/v1/tasks/submit",
            json={
                "task_data": {"task_id": "atask_negfee"},
                "payment": {"requester": "0xB", "agent": "0xA", "amount": 100, "fee": -5},
            },
        )
        assert resp.status_code == 422

    def test_huge_amount_is_422(self, submit_client) -> None:
        resp = submit_client.post(
            "/v1/tasks/submit",
            json={
                "task_data": {"task_id": "atask_huge"},
                "payment": {"requester": "0xB", "agent": "0xA", "amount": MAX_UNITS + 1},
            },
        )
        assert resp.status_code == 422

    def test_valid_payment_still_accepted(self, submit_client) -> None:
        resp = submit_client.post(
            "/v1/tasks/submit",
            json={
                "task_data": {"task_id": "atask_ok"},
                "payment": {"requester": "0xB", "agent": "0xA", "amount": 100, "fee": 360_000},
            },
        )
        assert resp.status_code == 200, resp.text
