"""#3478 pins — workflow step max_retries/timeout validated at create.

``max_retries`` was taken verbatim: ``-1`` made ``range(0)`` — the step
never ran, was still removed from ``remaining``, and the execution ended
COMPLETED (even for unimplemented actions). Huge values spun a
synchronous retry loop blocking the event loop. Now validated at create
(400 via ValueError), clamped to ≥1 attempt at run time for legacy
persisted defs, and retries await a bounded backoff.
"""

from __future__ import annotations

import asyncio

import pytest

from agent_app.workflow.orchestrator import (
    MAX_STEP_RETRIES,
    MAX_STEP_TIMEOUT,
    WorkflowExecution,
    WorkflowOrchestrator,
    WorkflowStatus,
    WorkflowStep,
    _validated_step_max_retries,
    _validated_step_timeout,
)


@pytest.fixture
def orch():
    return WorkflowOrchestrator(redis_url="redis://unused")


# --- create-time validation ---------------------------------------------------


@pytest.mark.parametrize("bad", [-1, -100, MAX_STEP_RETRIES + 1, 10**9])
def test_max_retries_out_of_range_rejected(bad):
    with pytest.raises(ValueError, match="max_retries"):
        _validated_step_max_retries(bad, 0)


@pytest.mark.parametrize("bad", ["3", 2.5, True, None, [1]])
def test_max_retries_non_integer_rejected(bad):
    with pytest.raises(ValueError, match="max_retries"):
        _validated_step_max_retries(bad, 0)


@pytest.mark.parametrize("ok", [0, 1, 3, MAX_STEP_RETRIES])
def test_max_retries_bounds_accepted(ok):
    assert _validated_step_max_retries(ok, 0) == ok


@pytest.mark.parametrize("bad", [0, -5, -0.1, float("inf"), float("nan"), "abc", None])
def test_timeout_invalid_rejected(bad):
    with pytest.raises(ValueError, match="timeout"):
        _validated_step_timeout(bad, 0)


@pytest.mark.parametrize("bad", [MAX_STEP_TIMEOUT + 1, 10**9])
def test_timeout_over_cap_rejected(bad):
    with pytest.raises(ValueError, match="timeout"):
        _validated_step_timeout(bad, 0)


@pytest.mark.parametrize("ok", [1, 300, 3600.5, MAX_STEP_TIMEOUT])
def test_timeout_bounds_accepted(ok):
    assert _validated_step_timeout(ok, 0) == float(ok)


@pytest.mark.asyncio
async def test_create_workflow_rejects_bad_step_limits(orch):
    with pytest.raises(ValueError, match="max_retries"):
        await orch.create_workflow(name="bad", steps=[{"action": "noop", "max_retries": -1}])
    with pytest.raises(ValueError, match="timeout"):
        await orch.create_workflow(name="bad", steps=[{"action": "noop", "timeout": 0}])
    with pytest.raises(ValueError, match="max_retries"):
        await orch.create_workflow(name="bad", steps=[{"action": "noop"}, {"action": "noop", "max_retries": 10**9}])


# --- every step must run --------------------------------------------------------


@pytest.mark.asyncio
async def test_failing_step_with_zero_retries_fails_execution(orch):
    """max_retries=0 still runs the step once — failure is FAILED, not
    a skipped step counted toward COMPLETED."""
    steps = [WorkflowStep(step_id="s1", agent_id="a", action="bogus", max_retries=0)]
    execution = WorkflowExecution(execution_id="e1", workflow_id="w1", steps=steps)
    await orch._execute_workflow_async(execution)
    assert execution.status == WorkflowStatus.FAILED
    assert steps[0].status.value == "failed"
    assert steps[0].step_id not in execution.results


@pytest.mark.asyncio
async def test_legacy_negative_max_retries_still_runs_step(orch):
    """A persisted def predating validation (max_retries=-1) must not
    skip the step — the runner clamps to ≥1 attempt."""
    steps = [WorkflowStep(step_id="s1", agent_id="a", action="noop", max_retries=-1)]
    execution = WorkflowExecution(execution_id="e2", workflow_id="w2", steps=steps)
    await orch._execute_workflow_async(execution)
    assert execution.status == WorkflowStatus.COMPLETED
    assert steps[0].step_id in execution.results


@pytest.mark.asyncio
async def test_completed_requires_every_step(orch):
    """Mixed workflow: one good step + one failing step -> FAILED, and
    the good step's result is still recorded."""
    steps = [
        WorkflowStep(step_id="ok", agent_id="a", action="noop"),
        WorkflowStep(step_id="bad", agent_id="a", action="bogus", max_retries=0),
    ]
    execution = WorkflowExecution(execution_id="e3", workflow_id="w3", steps=steps)
    await orch._execute_workflow_async(execution)
    assert execution.status == WorkflowStatus.FAILED
    assert "ok" in execution.results
    assert "bad" not in execution.results


# --- retries yield the event loop ----------------------------------------------


@pytest.mark.asyncio
async def test_retries_await_backoff(monkeypatch, orch):
    """Each retry attempt sleeps a bounded exponential backoff instead
    of spinning synchronously."""
    sleeps: list[float] = []

    async def _fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)

    monkeypatch.setattr(asyncio, "sleep", _fake_sleep)
    steps = [WorkflowStep(step_id="s1", agent_id="a", action="bogus", max_retries=2)]
    execution = WorkflowExecution(execution_id="e4", workflow_id="w4", steps=steps)
    await orch._execute_workflow_async(execution)
    assert execution.status == WorkflowStatus.FAILED
    # 3 attempts -> 2 backoff sleeps: 0.25 then 0.5.
    assert sleeps == [0.25, 0.5]


@pytest.mark.asyncio
async def test_backoff_capped(monkeypatch, orch):
    sleeps: list[float] = []

    async def _fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)

    monkeypatch.setattr(asyncio, "sleep", _fake_sleep)
    steps = [WorkflowStep(step_id="s1", agent_id="a", action="bogus", max_retries=10)]
    execution = WorkflowExecution(execution_id="e5", workflow_id="w5", steps=steps)
    await orch._execute_workflow_async(execution)
    assert execution.status == WorkflowStatus.FAILED
    assert len(sleeps) == 10
    assert all(s <= 5.0 for s in sleeps)
    assert sleeps[-1] == 5.0  # capped


# --- route surfaces 400 ---------------------------------------------------------


def test_create_route_returns_400_on_bad_limits(monkeypatch):
    # monkeypatch.setenv (not os.environ.setdefault) — process-global env
    # survives the test and the auth middleware then 401s unrelated route
    # tests in later files (cross-file pollution found in verification).
    monkeypatch.setenv("SECRET_KEY", "test-secret-key")
    monkeypatch.setenv("COORDINATOR_API_KEY", "test-operator-key-3478")
    from fastapi.testclient import TestClient

    from agent_app.main import app

    client = TestClient(app)
    resp = client.post(
        "/api/v1/agent/workflows",
        headers={"X-Api-Key": "test-operator-key-3478"},
        json={"name": "bad-limits", "steps": [{"action": "noop", "max_retries": -1}]},
    )
    assert resp.status_code == 400, resp.text
    assert "max_retries" in resp.json()["detail"]
