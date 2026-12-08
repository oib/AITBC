"""#3471: a failed task send must not drop the task nor let the same agent
re-win. Eligibility requires a deliverable http endpoint; a failed send
retries a different agent (bounded attempts, failed agents excluded); and
consecutive send failures bench an agent from selection for a cooldown."""

from __future__ import annotations

import time
from datetime import UTC, datetime
from unittest.mock import AsyncMock

import pytest

from agent_app.config import settings
from agent_app.routing.agent_discovery import AgentInfo, AgentStatus, AgentType
from agent_app.routing.load_balancer import (
    _MAX_SEND_ATTEMPTS,
    _SEND_FAILURE_COOLDOWN_SECONDS,
    _SEND_FAILURE_LIMIT,
    LoadBalancer,
    TaskDistributor,
    TaskPriority,
)


@pytest.fixture(autouse=True)
def _terminal_grace(monkeypatch: pytest.MonkeyPatch):
    """#4494: delivery failure inside the grace window requeues rather than
    counting terminal — these tests pin the per-pass send/retry/benching
    mechanics, so grace 0 keeps every failure immediately terminal exactly
    as the pins were written. The window itself is pinned in
    test_distribution_grace_requeue_4494.py."""
    monkeypatch.setattr(settings, "task_distribution_grace_seconds", 0.0)


def _agent_info(agent_id: str, endpoints: dict[str, str] | None = None) -> AgentInfo:
    now = datetime.now(UTC)
    return AgentInfo(
        agent_id=agent_id,
        agent_type=AgentType.WORKER,
        status=AgentStatus.ACTIVE,
        capabilities=[],
        services=[],
        endpoints=endpoints if endpoints is not None else {"http": f"http://{agent_id}:9000"},
        metadata={},
        last_heartbeat=now,
        registration_time=now,
    )


def _balancer_with(agents: list[AgentInfo]) -> LoadBalancer:
    registry = AsyncMock()
    registry.discover_agents = AsyncMock(return_value=agents)
    registry.agents = {a.agent_id: a for a in agents}
    registry.get_agent_by_id = lambda aid: next((a for a in agents if a.agent_id == aid), None)
    return LoadBalancer(registry=registry)


async def test_agent_without_http_endpoint_is_never_eligible() -> None:
    """The audit repro: an endpoint-less agent sorted first must not win —
    it could only ever fail the send."""
    lb = _balancer_with(
        [
            _agent_info("agent-noep", endpoints={}),
            _agent_info("agent-good"),
        ]
    )
    agent_id = await lb.assign_task({"task_id": "t-ep", "task_type": "x"})
    assert agent_id == "agent-good"


async def test_failed_send_retries_a_different_agent() -> None:
    lb = _balancer_with([_agent_info("a-bad"), _agent_info("a-good")])
    td = TaskDistributor(lb)
    calls: list[str] = []

    async def fake_send(agent_id: str, _msg: object) -> bool:
        calls.append(agent_id)
        return agent_id == "a-good"

    td._send_task_to_agent = fake_send  # type: ignore[method-assign]

    await td.submit_task({"task_id": "t-retry", "task_type": "x"}, TaskPriority.NORMAL)
    task_info = await td.priority_queues[TaskPriority.NORMAL].get()
    await td._distribute_task(task_info)

    # First pick failed, second pick (different agent) delivered.
    assert calls == ["a-bad", "a-good"]
    assert td.distribution_stats["tasks_distributed"] == 1
    assert td.distribution_stats["tasks_failed"] == 0
    assignment = lb.get_assignment("t-retry")
    assert assignment is not None
    assert assignment.agent_id == "a-good"
    assert assignment.status == "pending"
    # The failed attempt still released its capacity slot and counted.
    assert lb.agent_metrics["a-bad"].pending_tasks == 0
    assert lb.agent_metrics["a-bad"].failed_tasks == 1
    assert lb.agent_metrics["a-good"].pending_tasks == 1


async def test_send_retries_are_bounded() -> None:
    agents = [_agent_info(f"a{i}") for i in range(4)]
    lb = _balancer_with(agents)
    td = TaskDistributor(lb)
    calls: list[str] = []

    async def always_fail(agent_id: str, _msg: object) -> bool:
        calls.append(agent_id)
        return False

    td._send_task_to_agent = always_fail  # type: ignore[method-assign]

    await td.submit_task({"task_id": "t-bound", "task_type": "x"}, TaskPriority.NORMAL)
    task_info = await td.priority_queues[TaskPriority.NORMAL].get()
    await td._distribute_task(task_info)

    # Exactly _MAX_SEND_ATTEMPTS sends — the 4th agent is never tried.
    assert len(calls) == _MAX_SEND_ATTEMPTS
    assert "a3" not in calls
    assert td.distribution_stats["tasks_distributed"] == 0
    assert td.distribution_stats["tasks_failed"] == 1


async def test_single_dead_agent_fails_once_not_three_times() -> None:
    """With one agent there is no alternative — one send attempt, then the
    task fails (no pointless re-assign of the excluded agent)."""
    lb = _balancer_with([_agent_info("a-lonely")])
    td = TaskDistributor(lb)
    calls: list[str] = []

    async def always_fail(agent_id: str, _msg: object) -> bool:
        calls.append(agent_id)
        return False

    td._send_task_to_agent = always_fail  # type: ignore[method-assign]

    await td.submit_task({"task_id": "t-lone", "task_type": "x"}, TaskPriority.NORMAL)
    task_info = await td.priority_queues[TaskPriority.NORMAL].get()
    await td._distribute_task(task_info)

    assert calls == ["a-lonely"]
    assert td.distribution_stats["tasks_failed"] == 1


async def test_send_failure_streak_benches_agent_then_recovers() -> None:
    lb = _balancer_with([_agent_info("a-flaky")])

    for _ in range(_SEND_FAILURE_LIMIT - 1):
        lb.record_send_failure("a-flaky")
    assert await lb._find_eligible_agents({}) == ["a-flaky"]  # below limit

    lb.record_send_failure("a-flaky")
    assert lb._send_failure_active("a-flaky")
    assert await lb._find_eligible_agents({}) == []  # benched

    lb.record_send_success("a-flaky")
    assert await lb._find_eligible_agents({}) == ["a-flaky"]  # streak cleared

    # Cooldown expiry self-heals a still-failing agent's bench.
    for _ in range(_SEND_FAILURE_LIMIT):
        lb.record_send_failure("a-flaky")
    lb._send_failures["a-flaky"] = (
        _SEND_FAILURE_LIMIT,
        time.monotonic() - _SEND_FAILURE_COOLDOWN_SECONDS - 1,
    )
    assert not lb._send_failure_active("a-flaky")
    assert await lb._find_eligible_agents({}) == ["a-flaky"]
