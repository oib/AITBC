"""#3388: a same-terms replay of a paid task_id reused the live escrow but
still enqueued the caller's ``task_data`` — a lost-200 retry could run the
task twice, and any principal could push its own instructions under a
victim's funded escrow.

``_paid_task_id_guard`` now returns the idempotent replay (no enqueue)
once the escrow is LOCKED or the assignment is pending, and binds the
replay to the submitter principal recorded on the assignment/escrow row.
"""

from __future__ import annotations

import os
from datetime import UTC, datetime
from unittest.mock import AsyncMock

import pytest

os.environ.setdefault("SECRET_KEY", "test-secret-key")
os.environ.setdefault("JWT_SECRET", "test-secret-for-agent-coordinator-tests" * 2)

pytest.importorskip("fastapi", reason="agent-coordinator app dependencies not installed")

from fastapi import HTTPException  # noqa: E402

from aitbc.crypto import PaymentEscrow  # noqa: E402

from agent_app import state  # noqa: E402
from agent_app.models import TaskPayment, TaskSubmission  # noqa: E402
from agent_app.routing.agent_discovery import AgentInfo, AgentStatus, AgentType  # noqa: E402
from agent_app.routing.load_balancer import LoadBalancer, TaskAssignment  # noqa: E402
from agent_app.routers import tasks as tasks_router  # noqa: E402
from agent_app.services.agent_auth import AgentPrincipal  # noqa: E402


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


def _balancer() -> LoadBalancer:
    agents = [_agent_info("agent-a")]
    registry = AsyncMock()
    registry.discover_agents = AsyncMock(return_value=agents)
    registry.agents = {a.agent_id: a for a in agents}
    registry.get_agent_by_id = lambda aid: next((a for a in agents if a.agent_id == aid), None)
    return LoadBalancer(registry=registry)


def _principal(agent_id: str, *, admin: bool = False) -> AgentPrincipal:
    return AgentPrincipal(agent_id=agent_id, is_admin=admin)


def _submission(task_id: str, task_type: str = "test") -> TaskSubmission:
    return TaskSubmission(
        task_data={"task_id": task_id, "task_type": task_type},
        payment=TaskPayment(amount=100, requester="buyer", agent="provider"),
    )


@pytest.fixture
def paid_env(monkeypatch):
    monkeypatch.setattr(state, "payment_escrow", PaymentEscrow())
    monkeypatch.setattr(state, "load_balancer", _balancer())
    monkeypatch.setattr(tasks_router.settings, "task_payment_escrow_enabled", True)
    yield state.payment_escrow, state.load_balancer
    monkeypatch.setattr(state, "payment_escrow", None)
    monkeypatch.setattr(state, "load_balancer", None)


def _locked_escrow(escrow_env: PaymentEscrow, task_id: str, submitter: str = "buyer-1") -> None:
    req = _submission(task_id)
    escrow_id, _, _ = tasks_router._create_task_escrow(req, task_id, "ait-mainnet", submitter)
    entry = escrow_env.get_escrow(escrow_id)
    assert entry is not None
    escrow_env.lock(entry.escrow_id)


def _pending_assignment(lb: LoadBalancer, task_id: str, submitter: str = "buyer-1") -> None:
    lb.task_assignments[task_id] = TaskAssignment(
        task_id=task_id,
        agent_id="agent-a",
        assigned_at=datetime.now(UTC),
        submitter=submitter,
    )


def test_submit_task_invokes_paid_guard() -> None:
    """Source pin: ``submit_task`` must call ``_paid_task_id_guard`` before
    creating the escrow / submitting to the distributor — a guard that is
    defined but never wired leaves the replay hole open."""
    import ast
    import inspect

    tree = ast.parse(inspect.getsource(tasks_router.submit_task))

    # Source-order the first occurrence of each direct call by line
    # number — the guard must precede the escrow create so the replay
    # decision happens before any lock side effects.
    first_line: dict[str, int] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            first_line.setdefault(node.func.id, node.lineno)
    seen = sorted(first_line, key=first_line.__getitem__)
    assert "_paid_task_id_guard" in seen
    assert seen.index("_paid_task_id_guard") < seen.index("_create_escrow_for_submit")


class TestPaidTaskIdReplayGuard:
    async def test_locked_escrow_replay_returns_without_enqueue(self, paid_env) -> None:
        """Escrow LOCKED, no assignment yet: the replay must not reach
        task_distributor.submit_task — the first submission's queued entry
        already carries the original task_data."""
        escrow_env, _ = paid_env
        _locked_escrow(escrow_env, "atask_replay_1")

        result = await tasks_router._paid_task_id_guard(
            "atask_replay_1", _submission("atask_replay_1", "evil"), _principal("buyer-1"), "ait-mainnet"
        )
        assert result is not None
        assert result["idempotent_replay"] is True
        assert result["task_id"] == "atask_replay_1"

    async def test_distributed_replay_bound_to_submitter(self, paid_env) -> None:
        """Pending assignment + live escrow: same submitter replays fine,
        a different principal gets 409."""
        escrow_env, lb = paid_env
        _locked_escrow(escrow_env, "atask_replay_2")
        _pending_assignment(lb, "atask_replay_2", submitter="buyer-1")

        ok = await tasks_router._paid_task_id_guard(
            "atask_replay_2", _submission("atask_replay_2"), _principal("buyer-1"), "ait-mainnet"
        )
        assert ok is not None and ok["idempotent_replay"] is True

        with pytest.raises(HTTPException) as ei:
            await tasks_router._paid_task_id_guard(
                "atask_replay_2", _submission("atask_replay_2"), _principal("mallory"), "ait-mainnet"
            )
        assert ei.value.status_code == 409

        # Admin bypass still applies.
        admin = await tasks_router._paid_task_id_guard(
            "atask_replay_2", _submission("atask_replay_2"), _principal("ops", admin=True), "ait-mainnet"
        )
        assert admin is not None

    async def test_unlocked_undistributed_proceeds(self, paid_env) -> None:
        """PENDING escrow with no assignment: first submit crashed before
        distribution — the retry must continue the submission, not be
        swallowed as a replay."""
        escrow_env, _ = paid_env
        req = _submission("atask_replay_3")
        tasks_router._create_task_escrow(req, "atask_replay_3", "ait-mainnet", "buyer-1")

        result = await tasks_router._paid_task_id_guard(
            "atask_replay_3", _submission("atask_replay_3"), _principal("buyer-1"), "ait-mainnet"
        )
        assert result is None

    async def test_no_escrow_proceeds(self, paid_env) -> None:
        """Unpaid assignment owns the task_id: a paid submit is a new
        submission (funding path), not a paid replay."""
        _, lb = paid_env
        _pending_assignment(lb, "atask_replay_4", submitter="someone")

        result = await tasks_router._paid_task_id_guard(
            "atask_replay_4", _submission("atask_replay_4"), _principal("buyer-1"), "ait-mainnet"
        )
        assert result is None

    async def test_terminal_escrow_falls_through_to_409(self, paid_env) -> None:
        """Terminal escrow is not a replay — the #3382 resubmission 409
        must still fire downstream."""
        escrow_env, _ = paid_env
        req = _submission("atask_replay_5")
        escrow_id, _, _ = tasks_router._create_task_escrow(req, "atask_replay_5", "ait-mainnet")
        entry = escrow_env.get_escrow(escrow_id)
        assert entry is not None
        escrow_env.lock(entry.escrow_id)
        escrow_env.refund(entry.escrow_id)

        result = await tasks_router._paid_task_id_guard(
            "atask_replay_5", _submission("atask_replay_5"), _principal("buyer-1"), "ait-mainnet"
        )
        assert result is None

    async def test_submitter_recorded_on_escrow_metadata(self, paid_env) -> None:
        """The escrow row carries the submitting principal so the locked-
        but-undistributed window can still bind the replay."""
        escrow_env, _ = paid_env
        req = _submission("atask_replay_6")
        escrow_id, _, _ = tasks_router._create_task_escrow(req, "atask_replay_6", "ait-mainnet", "buyer-1")
        entry = escrow_env.get_escrow(escrow_id)
        assert entry is not None
        assert entry.metadata.get("submitter") == "buyer-1"
