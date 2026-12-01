"""#3395 pins: POST /tasks/queues/{priority}/clear stranded escrows.

Two defects shared one route:

- the sync ``def`` route drained ``asyncio.Queue`` objects from a worker
  thread — the drain must run on the event loop (``async def``);
- cleared tasks were dropped without running their
  ``on_distribution_failed`` refund, so a queued task carrying a locked
  escrow kept buyer funds until the timeout sweep.
"""

from __future__ import annotations

import asyncio
import os
from unittest.mock import AsyncMock, MagicMock

import pytest

os.environ.setdefault("SECRET_KEY", "test-secret-key")

pytest.importorskip("fastapi", reason="agent-coordinator app dependencies not installed")

from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from agent_app.config import settings  # noqa: E402
from agent_app.routers import tasks as tasks_router  # noqa: E402
from agent_app.routing.load_balancer import TaskDistributor, TaskPriority  # noqa: E402


@pytest.fixture
def route_client(monkeypatch):
    fake_state = MagicMock()
    fake_state.task_distributor = MagicMock()
    app = FastAPI()
    app.include_router(tasks_router.router, prefix="/v1")
    monkeypatch.setattr(tasks_router, "state", fake_state)
    monkeypatch.setattr(settings, "agent_msg_signature_mode", "disabled")
    return TestClient(app), fake_state


def test_clear_queue_route_is_async():
    """The drain touches asyncio.Queue — it must run on the loop."""
    assert asyncio.iscoroutinefunction(tasks_router.clear_queue)


def test_clear_queue_returns_drained_items():
    """load_balancer.clear_queue must hand the caller the drained task_info
    dicts so their refund callbacks can run — an int count strands them."""
    distributor = TaskDistributor(MagicMock())

    async def _seed():
        await distributor.submit_task({"task_id": "t-1"}, priority=TaskPriority.HIGH)
        await distributor.submit_task({"task_id": "t-2"}, priority=TaskPriority.HIGH)

    asyncio.run(_seed())
    cleared = distributor.clear_queue(TaskPriority.HIGH)
    assert isinstance(cleared, list)
    assert [item["task_data"]["task_id"] for item in cleared] == ["t-1", "t-2"]
    assert distributor.priority_queues[TaskPriority.HIGH].empty()


def test_clear_queue_runs_each_items_refund_callback(route_client):
    """The headline pin: every cleared task's on_distribution_failed must be
    awaited — that callback is what refunds a locked escrow (#3384)."""
    test_client, fake_state = route_client
    cb1 = AsyncMock()
    cb2 = AsyncMock()
    fake_state.task_distributor.clear_queue = MagicMock(
        return_value=[
            {"task_data": {"task_id": "t-1"}, "on_distribution_failed": cb1},
            {"task_data": {"task_id": "t-2"}, "on_distribution_failed": cb2},
            {"task_data": {"task_id": "t-3"}},  # unpaid — no callback
        ]
    )

    resp = test_client.post("/v1/tasks/queues/high/clear")

    assert resp.status_code == 200
    assert resp.json()["cleared_count"] == 3
    cb1.assert_awaited_once()
    cb2.assert_awaited_once()


def test_clear_queue_survives_a_raising_refund(route_client):
    """Guard: one failing refund must not strand the remaining callbacks."""
    test_client, fake_state = route_client
    bad = AsyncMock(side_effect=RuntimeError("rpc down"))
    good = AsyncMock()
    fake_state.task_distributor.clear_queue = MagicMock(
        return_value=[
            {"task_data": {"task_id": "t-1"}, "on_distribution_failed": bad},
            {"task_data": {"task_id": "t-2"}, "on_distribution_failed": good},
        ]
    )

    resp = test_client.post("/v1/tasks/queues/high/clear")

    assert resp.status_code == 200
    bad.assert_awaited_once()
    good.assert_awaited_once()
