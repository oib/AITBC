"""#3473: assign_task must be idempotent per task_id — a pending assignment
is reused (never overwritten, leaking the old agent's pending_tasks), a
terminal record may be replaced with consistent counters, and the unpaid
submit path refuses a task_id resubmission from a different submitter."""

from __future__ import annotations

import os
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

os.environ.setdefault("SECRET_KEY", "test-secret-key")
os.environ.setdefault("JWT_SECRET", "test-secret-for-agent-coordinator-tests" * 2)

pytest.importorskip("fastapi", reason="agent-coordinator app dependencies not installed")

from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from agent_app.config import settings  # noqa: E402
from agent_app.routers import tasks as tasks_router  # noqa: E402
from agent_app.routing.agent_discovery import AgentInfo, AgentStatus, AgentType  # noqa: E402
from agent_app.routing.load_balancer import (  # noqa: E402
    LoadBalancer,
    TaskAssignment,
    TaskDistributor,
)
from agent_app.services.agent_auth import AgentPrincipal, optional_agent  # noqa: E402


def _agent_info(agent_id: str) -> AgentInfo:
    now = datetime.now(UTC)
    return AgentInfo(
        agent_id=agent_id,
        agent_type=AgentType.WORKER,
        status=AgentStatus.ACTIVE,
        capabilities=[],
        services=[],
        endpoints={"http": f"http://{agent_id}:9000"},
        metadata={},
        last_heartbeat=now,
        registration_time=now,
    )


def _balancer_with(*agent_ids: str) -> LoadBalancer:
    agents = [_agent_info(a) for a in agent_ids]
    registry = AsyncMock()
    registry.discover_agents = AsyncMock(return_value=agents)
    registry.agents = {a.agent_id: a for a in agents}
    registry.get_agent_by_id = lambda aid: next((a for a in agents if a.agent_id == aid), None)
    return LoadBalancer(registry=registry)


async def test_assign_task_reuses_pending_assignment() -> None:
    """The audit repro: assigning the same task_id twice must return the
    live assignee — not mint a second record that leaks agent A's
    pending_tasks slot forever."""
    lb = _balancer_with("agent-a", "agent-b")
    first = await lb.assign_task({"task_id": "t-dup", "task_type": "x"}, submitter="buyer-1")
    second = await lb.assign_task({"task_id": "t-dup", "task_type": "x"}, submitter="buyer-1")

    assert first == second
    assert lb.total_assignments == 1
    winner = lb.get_assignment("t-dup")
    assert winner is not None and winner.status == "pending"
    assert lb.agent_metrics[winner.agent_id].pending_tasks == 1
    # The loser never held a slot.
    other = "agent-b" if winner.agent_id == "agent-a" else "agent-a"
    assert lb.agent_metrics.get(other, None) is None or lb.agent_metrics[other].pending_tasks == 0


async def test_assign_task_replaces_terminal_record_consistently() -> None:
    lb = _balancer_with("agent-a")
    await lb.assign_task({"task_id": "t-term", "task_type": "x"}, submitter="buyer-1")
    lb.fail_task("t-term", error_message="send_failed")
    assert lb.agent_metrics["agent-a"].pending_tasks == 0

    again = await lb.assign_task({"task_id": "t-term", "task_type": "x"}, submitter="buyer-1")
    assert again == "agent-a"
    assignment = lb.get_assignment("t-term")
    assert assignment is not None and assignment.status == "pending"
    # Counters: one failed attempt + one live pending — nothing leaked.
    assert lb.agent_metrics["agent-a"].pending_tasks == 1
    assert lb.agent_metrics["agent-a"].failed_tasks == 1
    assert lb.total_assignments == 2


async def test_assign_task_refuses_different_submitter_on_pending() -> None:
    lb = _balancer_with("agent-a")
    await lb.assign_task({"task_id": "t-own", "task_type": "x"}, submitter="buyer-a")

    hijack = await lb.assign_task({"task_id": "t-own", "task_type": "x"}, submitter="buyer-b")
    assert hijack is None
    assert lb.get_assignment("t-own").agent_id == "agent-a"  # type: ignore[union-attr]
    assert lb.total_assignments == 1

    # The owner replaying still gets the live assignee.
    replay = await lb.assign_task({"task_id": "t-own", "task_type": "x"}, submitter="buyer-a")
    assert replay == "agent-a"


async def test_distribute_task_skips_live_pending_assignment() -> None:
    """Belt-and-suspenders for non-router submit_task callers: a queued
    task whose task_id already has a pending assignment must not send a
    second delivery."""
    lb = _balancer_with("agent-a")
    lb.task_assignments["t-live"] = TaskAssignment(
        task_id="t-live", agent_id="agent-a", assigned_at=datetime.now(UTC), submitter="buyer-1"
    )
    td = TaskDistributor(lb)
    sent: list[str] = []

    async def spy_send(agent_id: str, _msg: object) -> bool:
        sent.append(agent_id)
        return True

    td._send_task_to_agent = spy_send  # type: ignore[method-assign]
    await td._distribute_task(
        {
            "task_data": {"task_id": "t-live", "task_type": "x"},
            "requirements": None,
            "chain_id": None,
            "submitter": "buyer-1",
            "submitted_at": datetime.now(UTC),
        }
    )
    assert sent == []
    assert td.distribution_stats["tasks_distributed"] == 0


# --- router-level unpaid ownership ------------------------------------------


def _seed_pending(lb: LoadBalancer, task_id: str, submitter: str, status: str = "pending") -> None:
    lb.task_assignments[task_id] = TaskAssignment(
        task_id=task_id,
        agent_id="agent-a",
        assigned_at=datetime.now(UTC),
        status=status,
        submitter=submitter,
    )


def _unpaid_client(monkeypatch: pytest.MonkeyPatch, principal: AgentPrincipal) -> tuple[TestClient, AsyncMock, LoadBalancer]:
    """App serving /v1/tasks with a real balancer, mocked distributor, and
    ``optional_agent`` overridden to ``principal``."""
    monkeypatch.setattr(settings, "agent_msg_signature_mode", "disabled")
    real_lb = _balancer_with("agent-a")
    distributor = SimpleNamespace(submit_task=AsyncMock(return_value=True))
    monkeypatch.setattr(
        tasks_router,
        "state",
        SimpleNamespace(task_distributor=distributor, load_balancer=real_lb, payment_escrow=None),
    )
    app = FastAPI()
    app.include_router(tasks_router.router, prefix="/v1")
    app.dependency_overrides[optional_agent] = lambda: principal
    return TestClient(app), distributor.submit_task, real_lb


def test_unpaid_resubmit_same_submitter_is_idempotent_replay(monkeypatch: pytest.MonkeyPatch) -> None:
    client, submit_mock, lb = _unpaid_client(monkeypatch, AgentPrincipal(agent_id="buyer-a"))
    _seed_pending(lb, "t-owned", "buyer-a")
    resp = client.post("/v1/tasks/submit", json={"task_data": {"task_id": "t-owned"}})
    assert resp.status_code == 200
    assert resp.json()["idempotent_replay"] is True
    submit_mock.assert_not_called()


def test_unpaid_resubmit_different_submitter_409(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "agent_msg_signature_mode", "disabled")
    real_lb = _balancer_with("agent-a")
    _seed_pending(real_lb, "t-owned", "buyer-a")
    distributor = SimpleNamespace(submit_task=AsyncMock(return_value=True))
    monkeypatch.setattr(
        tasks_router,
        "state",
        SimpleNamespace(task_distributor=distributor, load_balancer=real_lb, payment_escrow=None),
    )
    app = FastAPI()
    app.include_router(tasks_router.router, prefix="/v1")
    app.dependency_overrides[optional_agent] = lambda: AgentPrincipal(agent_id="buyer-b")
    resp = TestClient(app).post("/v1/tasks/submit", json={"task_data": {"task_id": "t-owned"}})
    assert resp.status_code == 409
    distributor.submit_task.assert_not_called()


def test_unpaid_resubmit_admin_bypass_replays(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "agent_msg_signature_mode", "disabled")
    real_lb = _balancer_with("agent-a")
    _seed_pending(real_lb, "t-owned", "buyer-a")
    distributor = SimpleNamespace(submit_task=AsyncMock(return_value=True))
    monkeypatch.setattr(
        tasks_router,
        "state",
        SimpleNamespace(task_distributor=distributor, load_balancer=real_lb, payment_escrow=None),
    )
    app = FastAPI()
    app.include_router(tasks_router.router, prefix="/v1")
    app.dependency_overrides[optional_agent] = lambda: AgentPrincipal(agent_id="root", is_admin=True)
    resp = TestClient(app).post("/v1/tasks/submit", json={"task_data": {"task_id": "t-owned"}})
    assert resp.status_code == 200
    assert resp.json()["idempotent_replay"] is True


def test_unpaid_terminal_assignment_allows_resubmit(monkeypatch: pytest.MonkeyPatch) -> None:
    """A completed/failed task_id is free for a genuinely new submission."""
    monkeypatch.setattr(settings, "agent_msg_signature_mode", "disabled")
    real_lb = _balancer_with("agent-a")
    _seed_pending(real_lb, "t-done", "buyer-a", status="completed")
    distributor = SimpleNamespace(submit_task=AsyncMock(return_value=True))
    monkeypatch.setattr(
        tasks_router,
        "state",
        SimpleNamespace(task_distributor=distributor, load_balancer=real_lb, payment_escrow=None),
    )
    app = FastAPI()
    app.include_router(tasks_router.router, prefix="/v1")
    app.dependency_overrides[optional_agent] = lambda: AgentPrincipal(agent_id="buyer-b")
    resp = TestClient(app).post("/v1/tasks/submit", json={"task_data": {"task_id": "t-done"}})
    assert resp.status_code == 200
    assert "idempotent_replay" not in resp.json()
    distributor.submit_task.assert_called_once()
    # The submitter identity is threaded into the assignment record.
    assert distributor.submit_task.call_args.kwargs["submitter"] == "buyer-b"


def test_paid_submission_skips_unpaid_ownership_check(monkeypatch: pytest.MonkeyPatch) -> None:
    """Paid task_ids keep the #1553 escrow-replay semantics — the ownership
    gate is unpaid-only."""
    monkeypatch.setattr(settings, "agent_msg_signature_mode", "disabled")
    monkeypatch.setattr(settings, "task_payment_escrow_enabled", False)
    real_lb = _balancer_with("agent-a")
    _seed_pending(real_lb, "atask_paid", "buyer-a")
    distributor = SimpleNamespace(submit_task=AsyncMock(return_value=True))
    monkeypatch.setattr(
        tasks_router,
        "state",
        SimpleNamespace(task_distributor=distributor, load_balancer=real_lb, payment_escrow=None),
    )
    app = FastAPI()
    app.include_router(tasks_router.router, prefix="/v1")
    app.dependency_overrides[optional_agent] = lambda: AgentPrincipal(agent_id="buyer-b")
    resp = TestClient(app).post(
        "/v1/tasks/submit",
        json={
            "task_data": {"task_id": "atask_paid"},
            "payment": {"requester": "0xBuyer", "agent": "0xAgent", "amount": 100},
        },
    )
    assert resp.status_code == 200
    distributor.submit_task.assert_called_once()
