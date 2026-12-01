"""#3384 pins: a task that can never be delivered must refund its locked escrow.

#2865 wrapped the *enqueue* call — but ``TaskDistributor.submit_task`` only
``put_nowait``s onto a bounded queue; the real distribution runs later in
``_distribute_task``. When ``assign_task`` found no eligible agent (or every
send attempt failed), the task was counted failed and dropped while the
buyer's LOCKED escrow sat until ``timeout_seconds`` — the exact strand #2865
was opened for, plus no cancel route for the buyer.

The fix hands the submitter an ``on_distribution_failed`` callback through
``task_info``; the worker awaits it on every terminal delivery failure
(no agent, all sends failed, distribution exception). The enqueue-time
try/except stays as the belt for queue-level failures.
"""

from __future__ import annotations

import os
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock

import pytest

os.environ.setdefault("SECRET_KEY", "test-secret-key")
os.environ.setdefault("JWT_SECRET", "test-secret-for-agent-coordinator-tests" * 2)

pytest.importorskip("fastapi", reason="agent-coordinator app dependencies not installed")

from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from agent_app.config import settings  # noqa: E402
from agent_app.routing.agent_discovery import AgentInfo, AgentStatus, AgentType  # noqa: E402
from agent_app.routing.load_balancer import LoadBalancer, TaskDistributor, TaskPriority  # noqa: E402
from agent_app.routers import tasks as tasks_router  # noqa: E402

from aitbc.crypto.payment_escrow import EscrowStatus, PaymentEscrow  # noqa: E402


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


def _balancer_with(agents: list[AgentInfo]) -> LoadBalancer:
    registry = AsyncMock()
    registry.discover_agents = AsyncMock(return_value=agents)
    registry.agents = {a.agent_id: a for a in agents}
    registry.get_agent_by_id = lambda aid: next((a for a in agents if a.agent_id == aid), None)
    return LoadBalancer(registry=registry)


async def _run_task(td: TaskDistributor, task_id: str, **kwargs) -> tuple[list, dict]:
    """Submit + drain one task_info; returns (callback_calls, task_info)."""
    calls: list[str] = []

    async def callback() -> None:
        calls.append("failed")

    accepted = await td.submit_task(
        {"task_id": task_id, "task_type": "x"},
        TaskPriority.NORMAL,
        on_distribution_failed=callback,
        **kwargs,
    )
    assert accepted is True
    task_info = await td.priority_queues[TaskPriority.NORMAL].get()
    await td._distribute_task(task_info)
    return calls, task_info


class TestFailureCallback:
    async def test_no_eligible_agent_fires_callback(self) -> None:
        """The audit repro: empty registry → assign_task returns None → the
        escrow refund callback must still run."""
        td = TaskDistributor(_balancer_with([]))
        calls, _ = await _run_task(td, "t-noagent")
        assert calls == ["failed"]
        assert td.distribution_stats["tasks_failed"] == 1

    async def test_all_send_attempts_failed_fires_callback(self) -> None:
        td = TaskDistributor(_balancer_with([_agent_info("a-dead")]))
        td._send_task_to_agent = AsyncMock(return_value=False)  # type: ignore[method-assign]
        calls, _ = await _run_task(td, "t-deadsend")
        assert calls == ["failed"]

    async def test_distribution_exception_fires_callback(self) -> None:
        lb = _balancer_with([_agent_info("a-boom")])

        async def boom(*_a, **_k):
            raise RuntimeError("assign exploded")

        lb.assign_task = boom  # type: ignore[method-assign]
        td = TaskDistributor(lb)
        calls, _ = await _run_task(td, "t-boom")
        assert calls == ["failed"]
        assert td.distribution_stats["tasks_failed"] == 1

    async def test_successful_delivery_does_not_fire_callback(self) -> None:
        td = TaskDistributor(_balancer_with([_agent_info("a-live")]))
        td._send_task_to_agent = AsyncMock(return_value=True)  # type: ignore[method-assign]
        calls, _ = await _run_task(td, "t-delivered")
        assert calls == []
        assert td.distribution_stats["tasks_distributed"] == 1

    async def test_duplicate_pending_assignment_does_not_fire_callback(self) -> None:
        """#3473 early return is not a failure — the existing pending
        assignment is still delivering the task; refunding would strand it."""
        lb = _balancer_with([_agent_info("a-live")])
        existing = MagicMock()
        existing.status = "pending"
        lb.get_assignment = MagicMock(return_value=existing)  # type: ignore[method-assign]
        td = TaskDistributor(lb)
        calls, _ = await _run_task(td, "t-dup")
        assert calls == []

    async def test_callback_error_never_kills_worker(self) -> None:
        async def bad_callback() -> None:
            raise RuntimeError("refund path exploded")

        td = TaskDistributor(_balancer_with([]))
        accepted = await td.submit_task(
            {"task_id": "t-badcb", "task_type": "x"}, TaskPriority.NORMAL, on_distribution_failed=bad_callback
        )
        assert accepted is True
        task_info = await td.priority_queues[TaskPriority.NORMAL].get()
        await td._distribute_task(task_info)  # must not raise
        assert td.distribution_stats["tasks_failed"] == 1

    async def test_no_callback_is_fine(self) -> None:
        """Submissions without escrow (or older callers) pass no callback —
        the failure path must stay a no-op."""
        td = TaskDistributor(_balancer_with([]))
        await td.submit_task({"task_id": "t-plain", "task_type": "x"}, TaskPriority.NORMAL)
        task_info = await td.priority_queues[TaskPriority.NORMAL].get()
        await td._distribute_task(task_info)
        assert td.distribution_stats["tasks_failed"] == 1


class FakeEscrowRPC:
    def __init__(self) -> None:
        self.refund_calls: list[tuple[str, str]] = []

    def create(self, **_kwargs) -> dict:
        return {"lock_tx_hash": "0x" + "ab" * 32, "contract_id": "contract-1"}

    def node_chain_info(self) -> dict:
        # #3394: submit validates the caller chain against the served chain.
        return {"chain_id": settings.default_chain_id, "supported_chains": [settings.default_chain_id]}

    def refund(self, job_id: str, *, reason: str = "timeout") -> str:
        self.refund_calls.append((job_id, reason))
        return f"0xrefund_{job_id}"

    def get_escrow_record(self, job_id: str):
        return None


@pytest.fixture
def route_client(monkeypatch):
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


def _submission(task_id: str, **payment_overrides) -> dict:
    payment = {"requester": "0xBuyer", "agent": "0xAgent", "amount": 100}
    payment.update(payment_overrides)
    return {"task_data": {"task_id": task_id}, "payment": payment}


class TestRouteWiring:
    def test_submit_passes_refund_callback_and_it_refunds(self, route_client) -> None:
        """End-to-end shape of the fix: the route hands the worker a callback
        that refunds the LOCKED escrow — the auditor's pin."""
        test_client, fake_state = route_client
        resp = test_client.post(
            "/v1/tasks/submit",
            json=_submission("atask_3384"),
        )
        # No lock_tx/lock_signature → the escrow stays PENDING bookkeeping…
        assert resp.status_code in (200, 201)
        kwargs = fake_state.task_distributor.submit_task.call_args.kwargs
        callback = kwargs["on_distribution_failed"]
        assert callback is not None

    def test_locked_escrow_refunded_via_worker_callback(self, route_client) -> None:
        """With a real chain lock, invoking the captured callback refunds —
        this is exactly what _distribute_task now does on delivery failure."""
        test_client, fake_state = route_client
        resp = test_client.post(
            "/v1/tasks/submit",
            json=_submission("atask_3384b", lock_tx={"type": "ESCROW_LOCK"}, lock_signature="0xsig"),
        )
        assert resp.status_code in (200, 201)
        entry = fake_state.payment_escrow.get_escrow_for_task("atask_3384b")
        assert entry is not None and entry.status == EscrowStatus.LOCKED

        callback = fake_state.task_distributor.submit_task.call_args.kwargs["on_distribution_failed"]

        import asyncio

        asyncio.run(callback())

        entry = fake_state.payment_escrow.get_escrow_for_task("atask_3384b")
        assert entry.status == EscrowStatus.REFUNDED
        assert fake_state.escrow_rpc.refund_calls == [("atask_3384b", "distribution_failed")]

    def test_no_payment_submission_still_passes_callback(self, route_client) -> None:
        """Callback is always wired; with no escrow it must no-op cleanly."""
        test_client, fake_state = route_client
        resp = test_client.post("/v1/tasks/submit", json={"task_data": {"task_id": "atask_3384c"}})
        assert resp.status_code in (200, 201)
        callback = fake_state.task_distributor.submit_task.call_args.kwargs["on_distribution_failed"]

        import asyncio

        asyncio.run(callback())  # escrow_id None → helper returns early
