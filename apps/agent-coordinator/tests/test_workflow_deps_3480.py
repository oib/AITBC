"""#3480 pins — workflow step dependencies resolve to minted ids.

``step_id``s are minted server-side (``wf_<ts>_<rand>_step_i``) after the
request, so any caller-supplied dependency string could never match —
every non-empty dependency list failed the run as "unsatisfiable".
Callers now reference steps by ``name``/``step_name`` or index; refs are
resolved to minted ids and the graph is validated at create time.
Also pinned: ``created_by`` comes from the principal, ``retry_count``
increments, and ``sleep`` actually sleeps.
"""

from __future__ import annotations

import os
import time

os.environ.setdefault("SECRET_KEY", "test-secret-key")
os.environ.setdefault("JWT_SECRET", "test-secret-for-agent-coordinator-tests" * 2)

import pytest

from agent_app.workflow.orchestrator import (
    WorkflowExecution,
    WorkflowOrchestrator,
    WorkflowStatus,
    WorkflowStep,
)


@pytest.fixture
def orch():
    return WorkflowOrchestrator(redis_url="redis://unused")


def _steps(orch: WorkflowOrchestrator, raw_steps: list[dict]) -> list[WorkflowStep]:
    """Build + resolve steps the way create_workflow does (no persistence)."""
    steps = [
        WorkflowStep(
            step_id=f"wf_test_step_{i}",
            agent_id=s.get("agent_id", ""),
            action=s.get("action", ""),
            parameters=s.get("parameters", {}),
            timeout=s.get("timeout", 300),
            max_retries=s.get("max_retries", 3),
        )
        for i, s in enumerate(raw_steps)
    ]
    orch._resolve_step_dependencies(steps, raw_steps)
    return steps


# --- dependency resolution ---------------------------------------------------


def test_depends_on_name_resolves_to_minted_id(orch):
    steps = _steps(
        orch,
        [
            {"name": "fetch", "action": "noop"},
            {"name": "render", "action": "noop", "depends_on": ["fetch"]},
        ],
    )
    assert steps[1].dependencies == [steps[0].step_id]
    assert steps[1].step_id != steps[0].step_id  # minted ids, not caller names


def test_depends_on_index_and_digit_string_resolve(orch):
    steps = _steps(
        orch,
        [
            {"action": "noop"},
            {"action": "noop", "depends_on": [0, "0"]},
            {"action": "noop", "depends_on": "0"},  # bare string = one ref
        ],
    )
    assert steps[1].dependencies == [steps[0].step_id, steps[0].step_id]
    assert steps[2].dependencies == [steps[0].step_id]


def test_legacy_dependencies_key_still_resolves(orch):
    steps = _steps(
        orch,
        [
            {"name": "a", "action": "noop"},
            {"action": "noop", "dependencies": ["a"]},
        ],
    )
    assert steps[1].dependencies == [steps[0].step_id]


def test_step_name_alias_step_name(orch):
    steps = _steps(
        orch,
        [
            {"step_name": "prep", "action": "noop"},
            {"action": "noop", "depends_on": ["prep"]},
        ],
    )
    assert steps[1].dependencies == [steps[0].step_id]


# --- create-time validation ---------------------------------------------------


def test_unknown_dependency_rejected_at_create(orch):
    with pytest.raises(ValueError, match="unknown dependency"):
        _steps(orch, [{"action": "noop"}, {"action": "noop", "depends_on": ["ghost"]}])


def test_index_out_of_range_rejected(orch):
    with pytest.raises(ValueError, match="out of range"):
        _steps(orch, [{"action": "noop", "depends_on": [7]}])


def test_self_dependency_rejected(orch):
    with pytest.raises(ValueError, match="itself"):
        _steps(orch, [{"name": "a", "action": "noop", "depends_on": ["a"]}])


def test_cycle_rejected_at_create(orch):
    with pytest.raises(ValueError, match="cyclic"):
        _steps(
            orch,
            [
                {"name": "a", "action": "noop", "depends_on": ["b"]},
                {"name": "b", "action": "noop", "depends_on": ["a"]},
            ],
        )


def test_duplicate_and_numeric_names_rejected(orch):
    with pytest.raises(ValueError, match="duplicate"):
        _steps(orch, [{"name": "a", "action": "noop"}, {"name": "a", "action": "noop"}])
    with pytest.raises(ValueError, match="must not be numeric"):
        _steps(orch, [{"name": "0", "action": "noop"}])


def test_non_list_dependencies_rejected(orch):
    with pytest.raises(ValueError, match="must be a list"):
        _steps(orch, [{"action": "noop", "depends_on": {"x": 1}}])


# --- execution honours resolved deps ------------------------------------------


@pytest.mark.asyncio
async def test_named_dependency_executes_in_order(orch):
    """The audit repro: non-empty deps used to fail 'unsatisfiable'."""
    raw = [
        {"name": "first", "action": "noop"},
        {"name": "second", "action": "noop", "depends_on": ["first"]},
    ]
    steps = _steps(orch, raw)
    execution = WorkflowExecution(
        execution_id="exec_dep",
        workflow_id="wf_dep",
        steps=[WorkflowStep(**s.to_dict()) for s in steps],
    )
    await orch._execute_workflow_async(execution)
    assert execution.status == WorkflowStatus.COMPLETED
    # Completion order follows the dependency edge.
    assert list(execution.results) == [steps[0].step_id, steps[1].step_id]


@pytest.mark.asyncio
async def test_diamond_dependencies_complete(orch):
    raw = [
        {"name": "a", "action": "noop"},
        {"name": "b", "action": "noop", "depends_on": ["a"]},
        {"name": "c", "action": "noop", "depends_on": ["a"]},
        {"name": "d", "action": "noop", "depends_on": ["b", "c"]},
    ]
    steps = _steps(orch, raw)
    execution = WorkflowExecution(
        execution_id="exec_diamond",
        workflow_id="wf_diamond",
        steps=[WorkflowStep(**s.to_dict()) for s in steps],
    )
    await orch._execute_workflow_async(execution)
    assert execution.status == WorkflowStatus.COMPLETED
    assert execution.results[steps[3].step_id]["status"] == "success"


# --- retry_count / sleep / created_by ------------------------------------------


@pytest.mark.asyncio
async def test_retry_count_increments_on_failure(orch):
    steps = _steps(orch, [{"action": "bogus-unimplemented", "max_retries": 2}])
    execution = WorkflowExecution(
        execution_id="exec_retry",
        workflow_id="wf_retry",
        steps=[WorkflowStep(**s.to_dict()) for s in steps],
    )
    await orch._execute_workflow_async(execution)
    assert execution.status == WorkflowStatus.FAILED
    # 3 attempts (max_retries=2), each failure counted.
    assert steps[0].retry_count == 3 or execution.steps[0].retry_count == 3


@pytest.mark.asyncio
async def test_sleep_action_actually_sleeps(orch):
    steps = _steps(orch, [{"action": "sleep", "parameters": {"seconds": 0.15}}])
    execution = WorkflowExecution(
        execution_id="exec_sleep",
        workflow_id="wf_sleep",
        steps=[WorkflowStep(**s.to_dict()) for s in steps],
    )
    start = time.monotonic()
    await orch._execute_workflow_async(execution)
    elapsed = time.monotonic() - start
    assert execution.status == WorkflowStatus.COMPLETED
    assert elapsed >= 0.12, f"sleep returned after {elapsed:.3f}s"


@pytest.mark.asyncio
async def test_sleep_duration_clamped_to_timeout_and_validated(orch):
    # Clamped: huge duration cannot park the workflow past its timeout.
    steps = _steps(orch, [{"action": "sleep", "parameters": {"seconds": 999}, "timeout": 0.05}])
    execution = WorkflowExecution(
        execution_id="exec_clamp",
        workflow_id="wf_clamp",
        steps=[WorkflowStep(**s.to_dict()) for s in steps],
    )
    start = time.monotonic()
    await orch._execute_workflow_async(execution)
    assert time.monotonic() - start < 0.5

    # Non-numeric duration fails the step instead of raising weirdly.
    steps = _steps(orch, [{"action": "sleep", "parameters": {"seconds": "abc"}, "max_retries": 0}])
    execution = WorkflowExecution(
        execution_id="exec_bad",
        workflow_id="wf_bad",
        steps=[WorkflowStep(**s.to_dict()) for s in steps],
    )
    await orch._execute_workflow_async(execution)
    assert execution.status == WorkflowStatus.FAILED
    assert "non-numeric" in (execution.steps[0].error or "")


@pytest.mark.asyncio
async def test_create_records_created_by_from_principal():
    """Route-level: created_by is the authenticated principal's agent_id,
    not caller free text."""
    from fastapi.testclient import TestClient

    from agent_app.main import app

    monkey_env = {"COORDINATOR_API_KEY": "test-operator-key-3480", "FOLLOWER_API_KEY": "follower-3480"}
    for k, v in monkey_env.items():
        os.environ[k] = v
    try:
        client = TestClient(app)
        resp = client.post(
            "/api/v1/agent/workflows",
            headers={"X-Api-Key": "test-operator-key-3480"},
            json={
                "name": "principal-check",
                "created_by": "mallory-free-text",
                "steps": [{"name": "s1", "action": "noop"}],
            },
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["created_by"] == "hub-coordinator"
    finally:
        for k in monkey_env:
            os.environ.pop(k, None)


def test_create_rejects_bad_graph_with_400():
    """Route-level: dependency validation surfaces as 400, not 500."""
    from fastapi.testclient import TestClient

    from agent_app.main import app

    os.environ["COORDINATOR_API_KEY"] = "test-operator-key-3480b"
    try:
        client = TestClient(app)
        resp = client.post(
            "/api/v1/agent/workflows",
            headers={"X-Api-Key": "test-operator-key-3480b"},
            json={
                "name": "bad-graph",
                "steps": [
                    {"name": "a", "action": "noop", "depends_on": ["b"]},
                    {"name": "b", "action": "noop", "depends_on": ["a"]},
                ],
            },
        )
        assert resp.status_code == 400, resp.text
        assert "cyclic" in resp.json()["detail"]
    finally:
        os.environ.pop("COORDINATOR_API_KEY", None)
