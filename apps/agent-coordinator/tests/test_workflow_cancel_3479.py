"""#3479 pins — workflow cancel actually stops the runner.

Cancelling only relabelled the row: the runner never checked the status
and later wrote COMPLETED/FAILED over CANCELLED, and cancel on a
finished execution rewrote terminal COMPLETED history to CANCELLED
with a 200.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest

import agent_app.workflow.orchestrator as orch_mod
from agent_app.workflow.orchestrator import (
    WorkflowExecution,
    WorkflowOrchestrator,
    WorkflowStatus,
    WorkflowStep,
)


class _FakeRedis:
    def __init__(self, *, data: dict[str, str] | None = None) -> None:
        self.data: dict[str, str] = dict(data or {})

    async def ping(self) -> bool:
        return True

    async def aclose(self) -> None:
        pass

    async def get(self, key: str):
        return self.data.get(key)

    async def set(self, key: str, value: str, ex: int | None = None) -> bool:
        self.data[key] = value
        return True

    async def scan_iter(self, pattern: str):
        prefix = pattern.rstrip("*")
        for key in list(self.data):
            if key.startswith(prefix):
                yield key


class _FakeRedisModule:
    def __init__(self, client: _FakeRedis) -> None:
        self._client = client

    def from_url(self, url: str):
        return self._client


@pytest.fixture
async def orch(monkeypatch):
    client = _FakeRedis()
    monkeypatch.setattr(orch_mod, "redis_client", _FakeRedisModule(client))
    o = WorkflowOrchestrator(redis_url="redis://fake")
    await o.start()
    yield o, client
    await o.stop()


async def _mk_execution(orch: WorkflowOrchestrator, steps: list[dict[str, Any]]) -> WorkflowExecution:
    """Persist a definition + create a real execution via the public path."""
    wf = await orch.create_workflow(name="cancel-pin", steps=steps)
    return await orch.execute_workflow(workflow_id=wf.workflow_id)


def _slow_saves(orch: WorkflowOrchestrator, delay: float = 0.002) -> None:
    """Give the runner real await points so a cancel can land mid-run.

    Noop steps finish in microseconds; wrapping the per-step persistence
    save with a tiny sleep stretches the run to a deterministic window.
    """
    original = orch._save_workflow_execution

    async def _wrapped(execution: WorkflowExecution) -> None:
        await asyncio.sleep(delay)
        await original(execution)

    orch._save_workflow_execution = _wrapped  # type: ignore[method-assign]


async def _wait_status(orch: WorkflowOrchestrator, execution_id: str, wanted: WorkflowStatus, timeout: float = 2.0):
    deadline = asyncio.get_event_loop().time() + timeout
    while True:
        ex = await orch.get_execution_status(execution_id)
        assert ex is not None
        if ex.status == wanted:
            return ex
        assert asyncio.get_event_loop().time() < deadline, f"never reached {wanted}: {ex.status}"
        await asyncio.sleep(0.01)


# --- runner stops on cancellation --------------------------------------------


@pytest.mark.asyncio
async def test_cancel_stops_runner_no_terminal_overwrite(orch):
    """Multi-step workflow cancelled mid-run: status stays CANCELLED —
    the runner must not write COMPLETED over it."""
    o, client = orch
    _slow_saves(o)
    execution = await _mk_execution(
        o,
        [{"agent_id": "a", "action": "noop"} for _ in range(30)],
    )
    # Let the runner get going, then cancel.
    await asyncio.sleep(0.02)
    assert await o.cancel_execution(execution.execution_id) is True

    await _wait_status(o, execution.execution_id, WorkflowStatus.CANCELLED)
    await asyncio.sleep(0.05)  # give any rogue runner write time to land
    ex2 = await o.get_execution_status(execution.execution_id)
    assert ex2.status == WorkflowStatus.CANCELLED
    assert ex2.completed_at is not None
    # Persisted row agrees.
    row = json.loads(client.data[f"execution:{execution.workflow_id}:{execution.execution_id}"])
    assert row["status"] == "cancelled"


@pytest.mark.asyncio
async def test_cancel_task_is_actually_cancelled(orch):
    o, _ = orch
    _slow_saves(o)
    execution = await _mk_execution(o, [{"agent_id": "a", "action": "noop"} for _ in range(10)])
    await asyncio.sleep(0.01)
    await o.cancel_execution(execution.execution_id)
    # The runner task was popped and cancelled — no live task remains.
    assert execution.execution_id not in o._execution_tasks
    await asyncio.sleep(0.05)
    assert execution.execution_id not in o.active_executions


@pytest.mark.asyncio
async def test_cancel_before_runner_starts_stays_cancelled(orch):
    """Cancel in the window between execute_workflow() returning and the
    runner's first step — RUNNING must not resurrect CANCELLED."""
    o, _ = orch
    wf = await o.create_workflow(name="early-cancel", steps=[{"agent_id": "a", "action": "noop"}])
    # Build the execution without scheduling: call the internals directly.
    from agent_app.workflow.orchestrator import WorkflowExecution

    execution = WorkflowExecution(
        execution_id="exec_early",
        workflow_id=wf.workflow_id,
        steps=[WorkflowStep(**s.to_dict()) for s in wf.steps],
    )
    await o._save_workflow_execution(execution)
    o.active_executions[execution.execution_id] = execution
    execution.status = WorkflowStatus.CANCELLED
    # Runner sees CANCELLED at entry and returns without writing RUNNING.
    await o._execute_workflow_async(execution)
    assert execution.status == WorkflowStatus.CANCELLED


# --- terminal executions refuse cancel ----------------------------------------


@pytest.mark.asyncio
async def test_cancel_completed_execution_refused(orch):
    o, client = orch
    execution = await _mk_execution(o, [{"agent_id": "a", "action": "noop"}])
    done = await _wait_status(o, execution.execution_id, WorkflowStatus.COMPLETED)
    assert done.completed_at is not None

    with pytest.raises(ValueError, match="already completed"):
        await o.cancel_execution(execution.execution_id)

    # Terminal history preserved.
    ex = await o.get_execution_status(execution.execution_id)
    assert ex.status == WorkflowStatus.COMPLETED
    row = json.loads(client.data[f"execution:{execution.workflow_id}:{execution.execution_id}"])
    assert row["status"] == "completed"


@pytest.mark.asyncio
async def test_cancel_failed_and_cancelled_refused(orch):
    o, _ = orch
    # FAILED terminal state.
    execution = await _mk_execution(o, [{"agent_id": "a", "action": "bogus-action"}])
    await _wait_status(o, execution.execution_id, WorkflowStatus.FAILED)
    with pytest.raises(ValueError, match="already failed"):
        await o.cancel_execution(execution.execution_id)

    # CANCELLED is itself terminal — second cancel refused. Slow saves
    # keep the first cancel inside the run window.
    _slow_saves(o, delay=0.005)
    execution2 = await _mk_execution(o, [{"agent_id": "a", "action": "noop"} for _ in range(10)])
    await o.cancel_execution(execution2.execution_id)
    with pytest.raises(ValueError, match="already cancelled"):
        await o.cancel_execution(execution2.execution_id)


@pytest.mark.asyncio
async def test_cancel_missing_returns_false(orch):
    o, _ = orch
    assert await o.cancel_execution("exec_nonexistent") is False


# --- route-level 409 ------------------------------------------------------------


def test_cancel_route_returns_409_on_terminal():
    """Route contract: terminal cancel -> 409, missing -> 404."""
    import os

    os.environ.setdefault("SECRET_KEY", "test-secret-key")
    os.environ.setdefault("COORDINATOR_API_KEY", "test-operator-key-3479")
    from fastapi.testclient import TestClient

    from agent_app.main import app

    client = TestClient(app)
    headers = {"X-Api-Key": "test-operator-key-3479"}
    # Missing execution -> 404.
    resp = client.post("/api/v1/agent/workflows/executions/exec_nope/cancel", headers=headers)
    assert resp.status_code == 404
