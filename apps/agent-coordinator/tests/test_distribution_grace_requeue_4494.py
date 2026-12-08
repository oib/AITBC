"""#4494 pins: the distribution-failure verdict must grant at least one full
quote round-trip before declaring a task undistributed — a same-second
verdict refunds a hire whose provider is mid-quote, which broke paid
agent-task hiring on the fixed mesh.

Two mechanisms, both pinned here:

1. delivery failure inside ``task_distribution_grace_seconds`` REQUEUES the
   task for a delayed retry instead of firing the terminal refund callback;
   only a failure past the window is terminal
2. the refund path itself is evidence-aware: lifecycle evidence stamped on
   the escrow row by the messaging quote flow (#3085) — provider quote,
   buyer acceptance, result delivery — means the task is alive outside the
   balancer delivery path and the refund must not fire at all
"""

from __future__ import annotations

import os
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest

os.environ.setdefault("SECRET_KEY", "test-secret-key")
os.environ.setdefault("JWT_SECRET", "test-secret-for-agent-coordinator-tests" * 2)

pytest.importorskip("fastapi", reason="agent-coordinator app dependencies not installed")

from agent_app.config import settings  # noqa: E402
from agent_app.routing.agent_discovery import AgentInfo, AgentStatus, AgentType  # noqa: E402
from agent_app.routing.load_balancer import LoadBalancer, TaskDistributor, TaskPriority  # noqa: E402

import asyncio  # noqa: E402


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


@pytest.fixture()
def fast_grace(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(settings, "task_distribution_grace_seconds", 90.0)
    monkeypatch.setattr(settings, "task_distribution_retry_seconds", 0.0)


async def _submit_and_distribute_once(td: TaskDistributor, task_id: str):
    """Submit a task with a recording callback and run exactly one delivery pass."""
    calls: list[str] = []

    async def callback() -> None:
        calls.append("failed")

    accepted = await td.submit_task(
        {"task_id": task_id, "task_type": "x"}, TaskPriority.NORMAL, on_distribution_failed=callback
    )
    assert accepted is True
    task_info = await td.priority_queues[TaskPriority.NORMAL].get()
    await td._distribute_task(task_info)
    return calls, task_info


class TestGraceRequeue:
    async def test_within_grace_failure_requeues_instead_of_callback(self, fast_grace) -> None:
        """The exact repro: discovery empty at delivery time — the verdict must
        NOT fire same-second; the task must be requeued for a retry."""
        td = TaskDistributor(_balancer_with([]))
        calls, task_info = await _submit_and_distribute_once(td, "t-grace")
        assert calls == [], "within-grace failure must not fire the terminal callback"
        assert td.distribution_stats["tasks_failed"] == 0, "a requeued task is not a terminal failure"
        assert task_info.get("requeue_count") == 1

    async def test_requeued_task_lands_back_on_queue(self, fast_grace) -> None:
        td = TaskDistributor(_balancer_with([]))
        _, task_info = await _submit_and_distribute_once(td, "t-requeue")
        await asyncio.sleep(0)  # retry delay is 0 in this fixture — let the requeue task run
        await asyncio.sleep(0)
        assert not td.priority_queues[TaskPriority.NORMAL].empty(), "requeued task must re-enter the queue"

    async def test_post_grace_failure_is_terminal(self, fast_grace, monkeypatch: pytest.MonkeyPatch) -> None:
        """Once the window is exhausted the verdict fires — buyer funds are
        not stranded forever when no agent ever appears."""
        td = TaskDistributor(_balancer_with([]))
        calls, task_info = await _submit_and_distribute_once(td, "t-terminal")
        assert calls == []  # first pass: within grace, requeued
        # age the task past the window and run the delivery pass again
        task_info["submitted_at"] = datetime.now(UTC) - timedelta(seconds=120)
        await td._distribute_task(task_info)
        assert calls == ["failed"]
        assert td.distribution_stats["tasks_failed"] == 1

    async def test_requeued_task_distributes_when_agent_appears(self, fast_grace) -> None:
        """The heal case the window exists for: the agent becomes discoverable
        before the window ends — delivery succeeds, no refund ever fires."""
        lb = _balancer_with([])
        td = TaskDistributor(lb)
        td._send_task_to_agent = AsyncMock(return_value=True)  # type: ignore[method-assign]
        calls, task_info = await _submit_and_distribute_once(td, "t-heal")
        assert calls == []
        # agent registers/re-registers — discovery now finds it
        agent = _agent_info("a-late")
        lb.registry.discover_agents = AsyncMock(return_value=[agent])
        lb.registry.agents = {"a-late": agent}
        lb.registry.get_agent_by_id = lambda aid: agent if aid == "a-late" else None
        await td._distribute_task(task_info)
        assert calls == []
        assert td.distribution_stats["tasks_distributed"] == 1

    async def test_distribution_exception_within_grace_requeues(self, fast_grace) -> None:
        lb = _balancer_with([_agent_info("a-boom")])

        async def boom(*_a, **_k):
            raise RuntimeError("assign exploded")

        lb.assign_task = boom  # type: ignore[method-assign]
        td = TaskDistributor(lb)
        calls, _ = await _submit_and_distribute_once(td, "t-boomgrace")
        assert calls == []
        assert td.distribution_stats["tasks_failed"] == 0


class TestEvidenceAwareRefund:
    """Router-side pins for the evidence check in
    ``_refund_escrow_after_failed_distribution`` — driven directly against the
    helper with a real PaymentEscrow, no HTTP layer needed."""

    def _entry_with_evidence(self, evidence: dict) -> object:
        from aitbc.crypto.payment_escrow import PaymentEscrow

        mgr = PaymentEscrow()
        entry = mgr.create_escrow("atask_ev", "chain-test", "0xBuyer", "0xAgent", 100, timeout=3600)
        entry.status = type(entry.status).LOCKED
        if entry.metadata is None:
            entry.metadata = {}
        entry.metadata.update(evidence)
        return mgr, entry

    async def test_quote_evidence_blocks_refund(self) -> None:
        from agent_app.routers import tasks as tasks_router

        mgr, entry = self._entry_with_evidence({"provider_quote_message_id": "msg_q1"})

        class FakeState:
            payment_escrow = mgr
            escrow_rpc = None  # no chain client: any refund attempt would raise — proof it never runs

        old = tasks_router.state
        tasks_router.state = FakeState()
        try:
            await tasks_router._refund_escrow_after_failed_distribution("atask_ev", entry.escrow_id)
        finally:
            tasks_router.state = old
        assert entry.status.name == "LOCKED", "quote-observed escrow must survive the distribution-failure refund"
        import time as _time

        assert entry.expires_at is not None and entry.expires_at > _time.time() + 3000, (
            "the evidence guard must leave the entry entirely untouched — an expiry pulled "
            "to now means the guard short-circuited nothing and the sweeper refund is armed"
        )

    async def test_acceptance_evidence_blocks_refund(self) -> None:
        from agent_app.routers import tasks as tasks_router

        mgr, entry = self._entry_with_evidence({"provider_quote_message_id": "msg_q1", "accepted_quote_message_id": "msg_a1"})

        class FakeState:
            payment_escrow = mgr
            escrow_rpc = None

        old = tasks_router.state
        tasks_router.state = FakeState()
        try:
            await tasks_router._refund_escrow_after_failed_distribution("atask_ev", entry.escrow_id)
        finally:
            tasks_router.state = old
        assert entry.status.name == "LOCKED"
        import time as _time

        assert entry.expires_at is not None and entry.expires_at > _time.time() + 3000

    async def test_no_evidence_refund_proceeds(self) -> None:
        """The guard must not blanket-disable the refund: a genuinely
        undistributed escrow (no lifecycle evidence) still refunds."""
        from agent_app.routers import tasks as tasks_router

        mgr, entry = self._entry_with_evidence({})

        class FakeRPC:
            def __init__(self) -> None:
                self.calls = []

        class FakeState:
            payment_escrow = mgr
            escrow_rpc = None  # refund submitter needs a client; without one the defer path runs

        old = tasks_router.state
        tasks_router.state = FakeState()
        try:
            await tasks_router._refund_escrow_after_failed_distribution("atask_ev", entry.escrow_id)
        finally:
            tasks_router.state = old
        # without a chain client the refund cannot fire on-chain — but the
        # defer path proves the evidence guard did NOT short-circuit: expiry
        # is pulled to now for the sweeper instead of the row surviving untouched
        assert entry.expires_at is not None and entry.expires_at <= __import__("time").time() + 1
