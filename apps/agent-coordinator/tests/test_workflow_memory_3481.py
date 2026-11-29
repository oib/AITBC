"""#3481 pins — workflow orchestrator memory-only mode actually stores.

With Redis unreachable the orchestrator claimed "memory-only mode" but
every ``_save_*``/``_load_*`` no-oped: create answered 200 with a
``workflow_id`` and execute then 404'd (the #2014 symptom back).
Definitions also carried a silent 24 h TTL, and RUNNING/PENDING
executions found at startup were loaded into ``active_executions`` but
never resumed or failed.
"""

from __future__ import annotations

import asyncio
import json

import pytest

import agent_app.workflow.orchestrator as orch_mod
from agent_app.workflow.orchestrator import (
    WorkflowExecution,
    WorkflowOrchestrator,
    WorkflowStatus,
)


class _FakeRedis:
    """Minimal async redis stand-in; records set() kwargs."""

    def __init__(self, *, ping_fails: bool = False, data: dict[str, str] | None = None) -> None:
        self.data: dict[str, str] = dict(data or {})
        self.set_calls: list[tuple[str, str, int | None]] = []
        self._ping_fails = ping_fails
        self.closed = False

    async def ping(self) -> bool:
        if self._ping_fails:
            raise ConnectionError("redis down")
        return True

    async def aclose(self) -> None:
        self.closed = True

    async def get(self, key: str):
        return self.data.get(key)

    async def set(self, key: str, value: str, ex: int | None = None) -> bool:
        self.data[key] = value
        self.set_calls.append((key, value, ex))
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
def dead_redis(monkeypatch):
    """Orchestrator whose Redis ping fails -> memory-only mode."""
    client = _FakeRedis(ping_fails=True)
    monkeypatch.setattr(orch_mod, "redis_client", _FakeRedisModule(client))
    orch = WorkflowOrchestrator(redis_url="redis://dead")
    return orch, client


async def _wait_terminal(orch: WorkflowOrchestrator, execution_id: str, timeout: float = 2.0) -> WorkflowExecution:
    deadline = asyncio.get_event_loop().time() + timeout
    while True:
        execution = await orch.get_execution_status(execution_id)
        assert execution is not None
        if execution.status in (WorkflowStatus.COMPLETED, WorkflowStatus.FAILED):
            return execution
        assert asyncio.get_event_loop().time() < deadline, f"execution {execution_id} never finished"
        await asyncio.sleep(0.01)


# --- memory-only mode stores for real ---------------------------------------


@pytest.mark.asyncio
async def test_memory_mode_create_execute_status_roundtrip(dead_redis):
    """The audit repro: create 200 -> execute 404. Memory mode must keep
    the full create -> execute -> status -> list surface working."""
    orch, _ = dead_redis
    await orch.start()
    assert orch.redis_client is None

    wf = await orch.create_workflow(
        name="mem-mode",
        steps=[{"agent_id": "a1", "action": "noop", "parameters": {}}],
        created_by="test",
    )
    # Definition persisted in the fallback store, not dropped.
    assert f"workflow:{wf.workflow_id}" in orch._memory_store

    execution = await orch.execute_workflow(workflow_id=wf.workflow_id, input_parameters={"x": 1})
    done = await _wait_terminal(orch, execution.execution_id)
    assert done.status == WorkflowStatus.COMPLETED
    assert done.input_parameters == {"x": 1}

    # Status resolves after the execution leaves active_executions.
    assert execution.execution_id not in orch.active_executions
    loaded = await orch.get_execution_status(execution.execution_id)
    assert loaded is not None and loaded.status == WorkflowStatus.COMPLETED

    # Lists see both definition and execution.
    assert [w.workflow_id for w in await orch.list_workflows()] == [wf.workflow_id]
    exs = await orch.list_executions(workflow_id=wf.workflow_id)
    assert [e.execution_id for e in exs] == [execution.execution_id]


@pytest.mark.asyncio
async def test_memory_mode_lists_and_lookup_isolate_workflows(dead_redis):
    orch, _ = dead_redis
    await orch.start()
    wf1 = await orch.create_workflow(name="w1", steps=[{"agent_id": "a", "action": "noop"}])
    wf2 = await orch.create_workflow(name="w2", steps=[{"agent_id": "b", "action": "noop"}])
    e1 = await orch.execute_workflow(wf1.workflow_id)
    e2 = await orch.execute_workflow(wf2.workflow_id)
    await _wait_terminal(orch, e1.execution_id)
    await _wait_terminal(orch, e2.execution_id)

    assert {w.workflow_id for w in await orch.list_workflows()} == {wf1.workflow_id, wf2.workflow_id}
    assert {e.execution_id for e in await orch.list_executions()} == {e1.execution_id, e2.execution_id}
    only1 = await orch.list_executions(workflow_id=wf1.workflow_id)
    assert [e.execution_id for e in only1] == [e1.execution_id]
    # Unknown ids 404-equivalent: no definition, no execution.
    assert await orch._load_workflow_definition("wf_nope") is None
    assert await orch.get_execution_status("exec_nope") is None


@pytest.mark.asyncio
async def test_memory_mode_cancel_works(dead_redis):
    orch, _ = dead_redis
    await orch.start()
    wf = await orch.create_workflow(name="c", steps=[{"agent_id": "a", "action": "noop"}])
    execution = await orch.execute_workflow(wf.workflow_id)
    assert await orch.cancel_execution(execution.execution_id) is True
    loaded = await orch.get_execution_status(execution.execution_id)
    assert loaded is not None and loaded.status == WorkflowStatus.CANCELLED


# --- definition TTL ----------------------------------------------------------


@pytest.mark.asyncio
async def test_definition_has_no_ttl_in_redis_mode(monkeypatch):
    """Definitions silently expired after 24 h — execute 404'd on a live
    workflow_id. The TTL is removed, not documented."""
    client = _FakeRedis()
    monkeypatch.setattr(orch_mod, "redis_client", _FakeRedisModule(client))
    orch = WorkflowOrchestrator(redis_url="redis://fake")
    await orch.start()

    wf = await orch.create_workflow(name="d", steps=[{"agent_id": "a", "action": "noop"}])
    def_sets = [c for c in client.set_calls if c[0] == f"workflow:{wf.workflow_id}"]
    assert def_sets and def_sets[0][2] is None  # ex=None — no expiry

    # Executions keep their bounded TTL.
    execution = await orch.execute_workflow(wf.workflow_id)
    ex_sets = [c for c in client.set_calls if c[0].startswith("execution:") and c[0].endswith(execution.execution_id)]
    assert ex_sets and all(c[2] == 86400 for c in ex_sets)


@pytest.mark.asyncio
async def test_memory_store_enforces_ttl(dead_redis):
    orch, _ = dead_redis
    orch._memory_set("k", "v", ttl=3600)
    assert orch._memory_get("k") == "v"
    orch._memory_store["k"] = ("v", 0.0)  # already expired
    assert orch._memory_get("k") is None
    assert "k" not in orch._memory_store
    assert orch._memory_get("missing") is None


# --- startup recovery ---------------------------------------------------------


def _execution_row(execution_id: str, workflow_id: str, status: WorkflowStatus) -> str:
    execution = WorkflowExecution(
        execution_id=execution_id,
        workflow_id=workflow_id,
        status=status,
    )
    return json.dumps(execution.to_dict())


@pytest.mark.asyncio
async def test_startup_fails_interrupted_executions(monkeypatch):
    """RUNNING/PENDING rows found at startup are never resumed — they must
    be failed honestly, not left RUNNING forever."""
    data = {
        "execution:wf1:exec_running": _execution_row("exec_running", "wf1", WorkflowStatus.RUNNING),
        "execution:wf1:exec_pending": _execution_row("exec_pending", "wf1", WorkflowStatus.PENDING),
        "execution:wf1:exec_done": _execution_row("exec_done", "wf1", WorkflowStatus.COMPLETED),
    }
    client = _FakeRedis(data=data)
    monkeypatch.setattr(orch_mod, "redis_client", _FakeRedisModule(client))
    orch = WorkflowOrchestrator(redis_url="redis://fake")
    await orch.start()

    # Nothing parked in active_executions — the dead process's state is gone.
    assert orch.active_executions == {}

    for exec_id in ("exec_running", "exec_pending"):
        row = json.loads(client.data[f"execution:wf1:{exec_id}"])
        assert row["status"] == WorkflowStatus.FAILED.value
        assert "restart" in row["error"]
        assert row["completed_at"] is not None
    # Terminal rows untouched.
    done = json.loads(client.data["execution:wf1:exec_done"])
    assert done["status"] == WorkflowStatus.COMPLETED.value

    # And they are loadable through the normal status path.
    loaded = await orch.get_execution_status("exec_running")
    assert loaded is not None and loaded.status == WorkflowStatus.FAILED
