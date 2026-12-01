"""#1553: POST /tasks/submit must not mint a second escrow on retry.

``task_id`` is the caller-visible natural key. Before the fix every submit
with a ``payment`` block called ``create_escrow`` unconditionally, so a retry
after a lost response locked the buyer's funds on-chain twice. The submit path
now reuses the still-active (PENDING/LOCKED) escrow for the same task_id.
"""

from __future__ import annotations

import os

import pytest

os.environ.setdefault("SECRET_KEY", "test-secret-key")

pytest.importorskip("fastapi", reason="agent-coordinator app dependencies not installed")

from fastapi import HTTPException  # noqa: E402

from aitbc.crypto import EscrowStatus, PaymentEscrow  # noqa: E402

from agent_app import state  # noqa: E402
from agent_app.models import TaskPayment, TaskSubmission  # noqa: E402
from agent_app.routers import tasks as tasks_router  # noqa: E402
from agent_app.services.chain_escrow import EscrowRPCError  # noqa: E402


def _submission(task_id: str) -> TaskSubmission:
    return TaskSubmission(
        task_data={"task_id": task_id, "task_type": "test"},
        payment=TaskPayment(amount=100, requester="buyer", agent="provider"),
    )


@pytest.fixture
def escrow_env(monkeypatch):
    monkeypatch.setattr(state, "payment_escrow", PaymentEscrow())
    monkeypatch.setattr(tasks_router.settings, "task_payment_escrow_enabled", True)
    yield state.payment_escrow
    monkeypatch.setattr(state, "payment_escrow", None)


class TestTaskSubmitEscrowDedup:
    def test_retry_reuses_active_escrow(self, escrow_env):
        req = _submission("task-dedup-1")
        escrow_id_1, _, status_1 = tasks_router._create_task_escrow(req, "task-dedup-1", "ait-mainnet")
        escrow_id_2, _, status_2 = tasks_router._create_task_escrow(req, "task-dedup-1", "ait-mainnet")

        assert escrow_id_1 == escrow_id_2
        assert status_1 == status_2 == EscrowStatus.PENDING.value
        # Exactly one escrow exists for the task — no duplicate lock possible.
        entries = [e for e in escrow_env._escrows.values() if e.task_id == "task-dedup-1"]
        assert len(entries) == 1

    def test_terminal_escrow_refuses_resubmission(self, escrow_env):
        """#3382: the chain escrow id IS the task_id — a terminal predecessor
        means the chain record is settled, so a 'fresh' escrow would collide
        with it (duplicate:true + old lock hash, old attestation release).
        Resubmission under the same id is refused; a new id is required."""
        req = _submission("task-dedup-2")
        escrow_id_1, _, _ = tasks_router._create_task_escrow(req, "task-dedup-2", "ait-mainnet")
        entry = escrow_env.get_escrow(escrow_id_1)
        assert entry is not None
        # Force terminal: PENDING -> LOCKED -> REFUNDED via direct status set
        # (refund needs LOCKED; lock bookkeeping-only keeps it off-chain).
        escrow_env.lock(entry.escrow_id)
        escrow_env.refund(entry.escrow_id)

        with pytest.raises(HTTPException) as ei:
            tasks_router._create_task_escrow(req, "task-dedup-2", "ait-mainnet")
        assert ei.value.status_code == 409
        assert "new task_id" in ei.value.detail
        # Still exactly one row — no phantom second escrow was minted.
        entries = [e for e in escrow_env._escrows.values() if e.task_id == "task-dedup-2"]
        assert len(entries) == 1

    def test_locked_escrow_replay_skips_second_lock(self, escrow_env):
        req = _submission("task-dedup-3")
        escrow_id, _, _ = tasks_router._create_task_escrow(req, "task-dedup-3", "ait-mainnet")
        entry = escrow_env.get_escrow(escrow_id)
        assert entry is not None
        escrow_env.lock(entry.escrow_id, submitter=lambda *a: "lock-tx-1")
        entry.contract_id = "contract-1"
        escrow_env.persist_entry(entry)

        # _lock_escrow_on_chain must return the stored contract id WITHOUT
        # calling PaymentEscrow.lock again (which would raise on non-PENDING).
        contract_id = tasks_router._lock_escrow_on_chain(entry, req.payment, "task-dedup-3")
        assert contract_id == "contract-1"
        assert entry.status == EscrowStatus.LOCKED

    def test_different_requester_same_task_id_is_not_a_replay(self, escrow_env):
        """#1553 merge-interaction: task_id is caller-chosen, so the dedup must
        be scoped to identical payment terms — a second buyer reusing the id
        must not inherit (or hijack) the first buyer's escrow."""
        req_a = _submission("task-dedup-4")
        escrow_id_a, _, _ = tasks_router._create_task_escrow(req_a, "task-dedup-4", "ait-mainnet")

        req_b = TaskSubmission(
            task_data={"task_id": "task-dedup-4", "task_type": "test"},
            payment=TaskPayment(amount=100, requester="other-buyer", agent="provider"),
        )
        with pytest.raises(ValueError, match="different payment terms"):
            tasks_router._create_task_escrow(req_b, "task-dedup-4", "ait-mainnet")

        # No second escrow was minted for the colliding id.
        entries = [e for e in escrow_env._escrows.values() if e.task_id == "task-dedup-4"]
        assert len(entries) == 1
        assert entries[0].escrow_id == escrow_id_a
        assert entries[0].requester == "buyer"

    def test_different_amount_same_task_id_is_not_a_replay(self, escrow_env):
        req_a = _submission("task-dedup-5")
        tasks_router._create_task_escrow(req_a, "task-dedup-5", "ait-mainnet")

        req_b = TaskSubmission(
            task_data={"task_id": "task-dedup-5", "task_type": "test"},
            payment=TaskPayment(amount=999, requester="buyer", agent="provider"),
        )
        with pytest.raises(ValueError, match="different payment terms"):
            tasks_router._create_task_escrow(req_b, "task-dedup-5", "ait-mainnet")

    def test_lock_425_retries_then_locks(self, escrow_env, monkeypatch):
        """#2738: the chain's 425 means 'lock not confirmed yet' — retry, don't 502."""
        monkeypatch.setattr(tasks_router, "_LOCK_NOT_CONFIRMED_DELAYS", (0.0,))
        monkeypatch.setattr(tasks_router, "_LOCK_RETRY_AFTER_CAP_SECONDS", 0.0)
        req = _submission("task-425")
        calls = []

        def flaky_lock(escrow, _payment, task_id):
            calls.append(task_id)
            if len(calls) == 1:
                raise EscrowRPCError(
                    "escrow RPC /rpc/escrow/create returned 425",
                    status_code=425,
                    retry_after=0,
                )
            escrow_env.lock(escrow.escrow_id, submitter=lambda *a: "0xlock")
            escrow.contract_id = "contract-1"
            escrow_env.persist_entry(escrow)
            return "contract-1"

        monkeypatch.setattr(tasks_router, "_lock_escrow_on_chain", flaky_lock)
        escrow_id, contract_id, status = tasks_router._create_task_escrow(req, "task-425", "ait-mainnet")

        assert calls == ["task-425", "task-425"]
        assert contract_id == "contract-1"
        assert status == EscrowStatus.LOCKED.value
        entry = escrow_env.get_escrow(escrow_id)
        assert entry is not None and entry.status == EscrowStatus.LOCKED

    def test_lock_400_does_not_retry(self, escrow_env, monkeypatch):
        monkeypatch.setattr(tasks_router, "_LOCK_NOT_CONFIRMED_DELAYS", (0.0,))
        monkeypatch.setattr(tasks_router, "_LOCK_RETRY_AFTER_CAP_SECONDS", 0.0)
        req = _submission("task-400")
        calls = []

        def bad_lock(_escrow, _payment, _task_id):
            calls.append(1)
            raise EscrowRPCError("escrow RPC /rpc/escrow/create returned 400", status_code=400)

        monkeypatch.setattr(tasks_router, "_lock_escrow_on_chain", bad_lock)
        with pytest.raises(EscrowRPCError):
            tasks_router._create_task_escrow(req, "task-400", "ait-mainnet")
        assert calls == [1]
        entry = escrow_env.get_escrow_for_task("task-400")
        assert entry is not None and entry.status == EscrowStatus.PENDING

    def test_lock_425_exhausts_retries_and_stays_pending(self, escrow_env, monkeypatch):
        monkeypatch.setattr(tasks_router, "_LOCK_NOT_CONFIRMED_DELAYS", (0.0, 0.0))
        monkeypatch.setattr(tasks_router, "_LOCK_RETRY_AFTER_CAP_SECONDS", 0.0)
        req = _submission("task-425-exhausted")
        calls = []

        def always_425(_escrow, _payment, _task_id):
            calls.append(1)
            raise EscrowRPCError("escrow RPC /rpc/escrow/create returned 425", status_code=425, retry_after=0)

        monkeypatch.setattr(tasks_router, "_lock_escrow_on_chain", always_425)
        with pytest.raises(EscrowRPCError):
            tasks_router._create_task_escrow(req, "task-425-exhausted", "ait-mainnet")
        assert calls == [1, 1, 1]
        entry = escrow_env.get_escrow_for_task("task-425-exhausted")
        assert entry is not None and entry.status == EscrowStatus.PENDING


class TestEscrowReplayTermsCoverage:
    """#2864: the replay 'same terms' check must cover timeout_seconds and
    auto_reinvest_pct — a retry with different terms must conflict, not
    silently inherit the first submission's escrow."""

    def _submission_with(self, task_id: str, **payment_kwargs) -> TaskSubmission:
        return TaskSubmission(
            task_data={"task_id": task_id, "task_type": "test"},
            payment=TaskPayment(amount=100, requester="buyer", agent="provider", **payment_kwargs),
        )

    def test_different_timeout_is_not_a_replay(self, escrow_env):
        tasks_router._create_task_escrow(self._submission_with("task-t1"), "task-t1", "ait-mainnet")
        # #3080: timeout_seconds below the escrow floor (900s) is rejected
        # before the terms check — use a distinct but fundable value.
        retry = self._submission_with("task-t1", timeout_seconds=1800.0)
        with pytest.raises(ValueError, match="different payment terms"):
            tasks_router._create_task_escrow(retry, "task-t1", "ait-mainnet")

    def test_different_auto_reinvest_is_not_a_replay(self, escrow_env):
        tasks_router._create_task_escrow(self._submission_with("task-t2", auto_reinvest_pct=25.0), "task-t2", "ait-mainnet")
        retry = self._submission_with("task-t2", auto_reinvest_pct=50.0)
        with pytest.raises(ValueError, match="different payment terms"):
            tasks_router._create_task_escrow(retry, "task-t2", "ait-mainnet")

    def test_dropped_auto_reinvest_is_not_a_replay(self, escrow_env):
        tasks_router._create_task_escrow(self._submission_with("task-t3", auto_reinvest_pct=25.0), "task-t3", "ait-mainnet")
        retry = self._submission_with("task-t3")
        with pytest.raises(ValueError, match="different payment terms"):
            tasks_router._create_task_escrow(retry, "task-t3", "ait-mainnet")

    def test_identical_extended_terms_still_replays(self, escrow_env):
        # #3080: 120s is below the escrow timeout floor — use a fundable value.
        req = self._submission_with("task-t4", timeout_seconds=1800.0, auto_reinvest_pct=10.0)
        first_id, _, _ = tasks_router._create_task_escrow(req, "task-t4", "ait-mainnet")
        second_id, _, _ = tasks_router._create_task_escrow(req, "task-t4", "ait-mainnet")
        assert first_id == second_id
        entries = [e for e in escrow_env._escrows.values() if e.task_id == "task-t4"]
        assert len(entries) == 1
