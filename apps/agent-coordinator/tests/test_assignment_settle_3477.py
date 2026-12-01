"""#3477 pins — assignment settle is pending-only and expiry settles route
through the #1749 guard on the event loop.

Bugs: ``complete_task`` was not idempotent — an assignment whose escrow
outlived the 1 h assignment timeout was decremented and counted twice
(the reaper marks it ``timeout`` and decrements; a later report or
escrow settle ran ``complete_task`` again). The escrow-expiry sweep and
the admin expire-stale route also called ``fail_task`` directly,
skipping the pending guard, and the attestation pass settled balancer
assignments from a worker thread.
"""

from __future__ import annotations

from typing import Any

import pytest
from datetime import UTC, datetime

from agent_app.routing.agent_discovery import AgentRegistry
from agent_app.routing.load_balancer import LoadBalancer, LoadMetrics, TaskAssignment


@pytest.fixture
def lb():
    return LoadBalancer(AgentRegistry())


def _assign(lb: LoadBalancer, task_id: str = "t1", agent: str = "a1") -> None:
    lb.task_assignments[task_id] = TaskAssignment(task_id=task_id, agent_id=agent, assigned_at=datetime.now(UTC))
    lb.agent_metrics[agent] = LoadMetrics(pending_tasks=1)


# --- complete_task/fail_task are pending-only ---------------------------------


def test_complete_task_noop_on_terminal_assignment(lb):
    _assign(lb)
    lb.complete_task("t1", success=True)
    m = lb.agent_metrics["a1"]
    assert m.pending_tasks == 0 and m.completed_tasks == 1

    # Late duplicate report: nothing moves.
    lb.complete_task("t1", success=False, error_message="late")
    lb.fail_task("t1", error_message="late2")
    assert m.pending_tasks == 0 and m.completed_tasks == 1 and m.failed_tasks == 0
    assert lb.task_assignments["t1"].status == "completed"


def test_fail_task_noop_after_timeout_reap(lb):
    """The audit repro: reaper marks timeout + decrements; a later
    escrow settle must not decrement/count again."""
    _assign(lb)
    lb.expire_stale_assignments(max_age_seconds=-1)  # force-expire
    m = lb.agent_metrics["a1"]
    assert lb.task_assignments["t1"].status == "timeout"
    assert m.pending_tasks == 0 and m.failed_tasks == 1

    lb.fail_task("t1", error_message="escrow_expired")
    lb.complete_task("t1", success=True)
    assert m.pending_tasks == 0 and m.failed_tasks == 1 and m.completed_tasks == 0
    assert lb.task_assignments["t1"].status == "timeout"


def test_fail_task_still_works_on_pending(lb):
    _assign(lb)
    lb.fail_task("t1", error_message="send_failed")
    m = lb.agent_metrics["a1"]
    assert m.pending_tasks == 0 and m.failed_tasks == 1
    assert lb.task_assignments["t1"].status == "failed"


def test_complete_task_unknown_id_still_warns_not_crash(lb):
    lb.complete_task("nope", success=True)  # must not raise
    lb.fail_task("nope")


# --- expiry callers route through the pending-guarded settle ------------------


def test_admin_expire_route_uses_pending_guard():
    """Source pin: the admin expire-stale route must call
    _settle_load_balancer_assignment, not fail_task directly."""
    import inspect

    from agent_app.routers import tasks as tasks_mod

    src = inspect.getsource(tasks_mod.expire_stale_escrows)
    assert "_settle_load_balancer_assignment" in src
    assert "fail_task" not in src


def test_sweep_uses_pending_guard_and_settles_on_loop():
    """Source pin: sweep_stale_escrows settles via the guarded helper on
    the event loop (after to_thread), and _escrow_sweep_pass returns the
    released task ids instead of settling inside the thread."""
    import inspect

    import agent_app.lifespan as lifespan_mod

    sweep_src = inspect.getsource(lifespan_mod.sweep_stale_escrows)
    assert "_settle_load_balancer_assignment" in sweep_src
    assert "fail_task" not in sweep_src
    assert "to_thread(_escrow_sweep_pass" in sweep_src

    pass_src = inspect.getsource(lifespan_mod._escrow_sweep_pass)
    assert "pass_result.released" in pass_src
    # The thread-side pass must not touch the balancer.
    assert "_settle_load_balancer_assignment" not in pass_src
    assert "complete_task" not in pass_src and "fail_task" not in pass_src


# --- attestation pass defers the settle ----------------------------------------


@pytest.mark.asyncio
async def test_attestation_pass_collects_released_ids(monkeypatch):
    """_attestation_release_pass returns released task_ids for the
    event-loop settle instead of calling the balancer itself."""
    import agent_app.lifespan as lifespan_mod
    import agent_app.state as state_mod

    class _Entry:
        escrow_id = "esc-1"
        task_id = "task-1"
        chain_id = "c"
        requester = "buyer"
        agent = "agent"
        amount = 100
        tx_hash_lock = "0xlock"
        expires_at = None
        locked_at = 0.0
        created_at = 0.0
        metadata: dict[str, Any] = {}

    class _Mgr:
        def get_escrows_by_status(self, status):
            return [_Entry()]

        def release(self, escrow_id, submitter=None):
            return _Entry()

        def persist_entry(self, entry):
            pass

    import types

    class _Submitter:
        last_response: dict[str, Any] = {}

        def __call__(self):
            return None

    class _Rpc:
        def transaction_probe(self, tx_hash, chain_id=None):
            # #3382: sealed lock position so the attestation pass proceeds.
            return {"status": "confirmed", "block_height": 5, "transaction_id": 1, "tx_hash": tx_hash}

    monkeypatch.setattr(state_mod, "escrow_rpc", _Rpc())
    monkeypatch.setattr(state_mod, "load_balancer", None)

    # #3393: attested_units must cover the 100-unit agreed price for the
    # sweep to release — an under-attestation now holds for review.
    fake_attestation = types.SimpleNamespace(tx_hash="0xjob", attested_units=150)
    monkeypatch.setattr("agent_app.services.attestation.find_sealed_attestation", lambda *a, **k: fake_attestation)
    monkeypatch.setattr("agent_app.services.chain_escrow.make_release_submitter", lambda *a, **k: _Submitter())
    from agent_app.config import settings

    monkeypatch.setattr(settings, "task_payment_attest_release_enabled", True)

    result = lifespan_mod._attestation_release_pass(_Mgr())
    assert result.released == ("task-1",)
    assert result.attested == {"task-1": "0xjob"}


# --- end-to-end: settle helper honours the guard -------------------------------


@pytest.mark.asyncio
async def test_settle_helper_noop_on_terminal(monkeypatch):
    import agent_app.state as state_mod
    from agent_app.routers.tasks import _settle_load_balancer_assignment

    lb = LoadBalancer(AgentRegistry())
    monkeypatch.setattr(state_mod, "load_balancer", lb)
    _assign(lb)
    lb.complete_task("t1", success=True)
    # Already terminal — the guarded settle must refuse.
    assert _settle_load_balancer_assignment("t1", success=False) is False
    m = lb.agent_metrics["a1"]
    assert m.completed_tasks == 1 and m.failed_tasks == 0
