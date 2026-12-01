"""#3382 pins: resubmitting a task_id whose escrow went terminal must not
mint a phantom LOCKED row, and an attestation must bind to the escrow
instance whose lock it postdates.

The exploit: escrow for task T settles terminal → resubmit T → the chain
answers ``duplicate: true`` with the OLD lock hash (the idempotent create
skips lock-material verification) → the new row records LOCKED with the
old hash → provider works → the OLD buyer attestation "releases" the new
row with the old release hash → unpaid work, repeatable without limit.

Arms pinned here:

1. ``_create_task_escrow`` refuses (409) a task_id whose newest escrow row
   is terminal — task_id is single-use per chain escrow.
2. ``find_sealed_attestation(not_before=…)`` skips attestations sealed at
   or before this instance's lock position.
3. The attestation release pass probes the lock position first: unknown →
   defer (never release/refund on an unproven order); provably dead lock →
   no deferral, expire decides; old attestation → no release.
4. ``_verify_buyer_attestation`` on the complete path refuses an
   attestation that does not postdate the row's lock.
"""

from __future__ import annotations

import os
import time
from unittest.mock import AsyncMock, MagicMock

import pytest

os.environ.setdefault("SECRET_KEY", "test-secret-key")
os.environ.setdefault("JWT_SECRET", "test-secret-for-agent-coordinator-tests" * 2)

pytest.importorskip("fastapi", reason="agent-coordinator app dependencies not installed")

from fastapi import HTTPException  # noqa: E402

from agent_app import state  # noqa: E402
from agent_app.config import settings  # noqa: E402
from agent_app.models import TaskPayment, TaskSubmission  # noqa: E402
from agent_app.routers import tasks as tasks_router  # noqa: E402
from agent_app.services.attestation import (  # noqa: E402
    chain_position,
    find_sealed_attestation,
)

from aitbc.crypto import EscrowStatus, PaymentEscrow  # noqa: E402

BUYER = "0xBuyer"
PROVIDER = "0xProvider"
TASK_ID = "atask_3382_phantom"
LOCK_TX = "0x" + "11" * 32
JOB_TX = "0x" + "ab" * 32
CHAIN_ID = "ait-test-chain"


def _submission(task_id: str) -> TaskSubmission:
    return TaskSubmission(
        task_data={"task_id": task_id},
        payment=TaskPayment(amount=100, requester=BUYER, agent=PROVIDER),
    )


def _attestation_row(tx_hash: str, task_id: str, *, height: int, tx_id: int, **over) -> dict:
    row = {
        "transaction_id": tx_id,
        "tx_hash": tx_hash,
        "block_height": height,
        "sender": BUYER,
        "type": "GPU_MARKET",
        "status": "confirmed",
        "payload": {
            "action": "software_job",
            "status": "completed",
            "job_id": task_id,
            "result_hash": "0x" + "cd" * 32,
            "buyer_address": BUYER,
            "provider_address": PROVIDER,
            "actual_cost": "1",
        },
    }
    row.update(over)
    return row


class _ListRPC:
    """ChainEscrowClient stand-in: scripted tx list + lock probe."""

    def __init__(self, rows=None, lock_probe=None):
        self.rows = rows if rows is not None else []
        self.lock_probe = (
            lock_probe
            if lock_probe is not None
            else {
                "status": "confirmed",
                "block_height": 5,
                "transaction_id": 1,
                "tx_hash": LOCK_TX,
            }
        )
        self.release_calls: list[dict] = []
        self.status_calls: list[str] = []

    def list_transactions(self, *, transaction_type, job_id, chain_id=None, limit=50, before_id=None):
        return [r for r in self.rows if (r.get("payload") or {}).get("job_id") == job_id]

    def transaction_probe(self, tx_hash, chain_id=None):
        return self.lock_probe

    def transaction_status(self, tx_hash, chain_id=None):
        self.status_calls.append(tx_hash)
        if tx_hash == JOB_TX:
            return self.rows[0] if self.rows else None
        return self.lock_probe

    def release(self, job_id, **kwargs):
        self.release_calls.append({"job_id": job_id, **kwargs})
        return {"tx_hash": "0x" + "ef" * 32}

    def refund(self, job_id, *, reason="timeout"):
        return "0x" + "99" * 32

    def get_escrow_record(self, job_id):
        # #3381: bound submitters probe the escrow record first; None means
        # "no record" — the settle POST's own state machine answers.
        return None


# --------------------------------------------------------------------------- #
# Arm 1 — terminal predecessor refuses resubmission
# --------------------------------------------------------------------------- #


class TestTerminalPredecessorRefused:
    @pytest.fixture
    def escrow_env(self, monkeypatch):
        monkeypatch.setattr(state, "payment_escrow", PaymentEscrow())
        monkeypatch.setattr(settings, "task_payment_escrow_enabled", True)
        yield state.payment_escrow
        monkeypatch.setattr(state, "payment_escrow", None)

    def _terminal_entry(self, escrow: PaymentEscrow, task_id: str):
        req = _submission(task_id)
        escrow_id, _, _ = tasks_router._create_task_escrow(req, task_id, CHAIN_ID)
        entry = escrow.get_escrow(escrow_id)
        escrow.lock(entry.escrow_id)
        escrow.refund(entry.escrow_id)
        return entry

    def test_refunded_predecessor_refuses_resubmit(self, escrow_env):
        self._terminal_entry(escrow_env, TASK_ID)
        with pytest.raises(HTTPException) as ei:
            tasks_router._create_task_escrow(_submission(TASK_ID), TASK_ID, CHAIN_ID)
        assert ei.value.status_code == 409
        assert "new task_id" in ei.value.detail

    def test_released_predecessor_refuses_resubmit(self, escrow_env):
        req = _submission(TASK_ID)
        escrow_id, _, _ = tasks_router._create_task_escrow(req, TASK_ID, CHAIN_ID)
        entry = escrow_env.get_escrow(escrow_id)
        escrow_env.lock(entry.escrow_id)
        escrow_env.release(entry.escrow_id)
        with pytest.raises(HTTPException) as ei:
            tasks_router._create_task_escrow(_submission(TASK_ID), TASK_ID, CHAIN_ID)
        assert ei.value.status_code == 409

    def test_active_predecessor_still_replays(self, escrow_env):
        """Guard: the #1553 lost-response retry path is untouched — an ACTIVE
        escrow still replays to the same row."""
        req = _submission(TASK_ID)
        id1, _, _ = tasks_router._create_task_escrow(req, TASK_ID, CHAIN_ID)
        id2, _, _ = tasks_router._create_task_escrow(req, TASK_ID, CHAIN_ID)
        assert id1 == id2

    def test_new_task_id_gets_fresh_escrow(self, escrow_env):
        self._terminal_entry(escrow_env, TASK_ID)
        other = "atask_3382_other"
        escrow_id, _, status = tasks_router._create_task_escrow(_submission(other), other, CHAIN_ID)
        assert escrow_id is not None and status == EscrowStatus.PENDING.value


# --------------------------------------------------------------------------- #
# Arm 2 — find_sealed_attestation instance binding
# --------------------------------------------------------------------------- #


class TestAttestationInstanceBinding:
    def test_attestation_before_lock_is_skipped(self):
        """The phantom shape: an attestation sealed BEFORE this row's lock
        belongs to a previous escrow instance — never a valid proof."""
        rpc = _ListRPC(rows=[_attestation_row(JOB_TX, TASK_ID, height=3, tx_id=50)])
        # Lock sealed at (5, 1); attestation at (3, 50) predates it.
        assert find_sealed_attestation(rpc, task_id=TASK_ID, chain_id=CHAIN_ID, buyer=BUYER, provider=PROVIDER) is not None
        assert (
            find_sealed_attestation(rpc, task_id=TASK_ID, chain_id=CHAIN_ID, buyer=BUYER, provider=PROVIDER, not_before=(5, 1))
            is None
        )

    def test_attestation_after_lock_is_found(self):
        rpc = _ListRPC(rows=[_attestation_row(JOB_TX, TASK_ID, height=11, tx_id=42)])
        found = find_sealed_attestation(
            rpc, task_id=TASK_ID, chain_id=CHAIN_ID, buyer=BUYER, provider=PROVIDER, not_before=(5, 1)
        )
        assert found is not None and found.tx_hash == JOB_TX

    def test_same_height_later_tx_binds(self):
        """Same block, higher tx_id → still after the lock."""
        rpc = _ListRPC(rows=[_attestation_row(JOB_TX, TASK_ID, height=5, tx_id=9)])
        found = find_sealed_attestation(
            rpc, task_id=TASK_ID, chain_id=CHAIN_ID, buyer=BUYER, provider=PROVIDER, not_before=(5, 1)
        )
        assert found is not None

    def test_unorderable_row_skipped_when_binding(self):
        row = _attestation_row(JOB_TX, TASK_ID, height=11, tx_id=42)
        del row["transaction_id"]
        rpc = _ListRPC(rows=[row])
        assert (
            find_sealed_attestation(rpc, task_id=TASK_ID, chain_id=CHAIN_ID, buyer=BUYER, provider=PROVIDER, not_before=(5, 1))
            is None
        )

    def test_no_binding_keeps_legacy_behaviour(self):
        rpc = _ListRPC(rows=[_attestation_row(JOB_TX, TASK_ID, height=3, tx_id=50)])
        assert find_sealed_attestation(rpc, task_id=TASK_ID, chain_id=CHAIN_ID, buyer=BUYER, provider=PROVIDER) is not None

    def test_chain_position_helper(self):
        assert chain_position({"block_height": 7, "transaction_id": 9}) == (7, 9)
        assert chain_position({"block_height": 7}) is None
        assert chain_position({"block_height": "x", "transaction_id": 1}) is None
        assert chain_position(None) is None
        assert chain_position({"block_height": 7, "transaction_id": 9, "state": "pending"}) == (7, 9)


# --------------------------------------------------------------------------- #
# Arm 3 — release pass lock-position gate
# --------------------------------------------------------------------------- #


class _PassEnv:
    def __init__(self, monkeypatch, rpc):
        self.escrow = PaymentEscrow()
        self.rpc = rpc
        monkeypatch.setattr(state, "payment_escrow", self.escrow)
        monkeypatch.setattr(state, "escrow_rpc", rpc)
        monkeypatch.setattr(state, "load_balancer", None)
        monkeypatch.setattr(settings, "task_payment_attest_release_enabled", True)
        monkeypatch.setattr(settings, "task_payment_attest_release_batch_size", 25)

    def locked_entry(self, task_id: str = TASK_ID):
        entry = self.escrow.create_escrow(task_id=task_id, chain_id=CHAIN_ID, requester=BUYER, agent=PROVIDER, amount=100)
        self.escrow.lock(entry.escrow_id, submitter=lambda *_a: LOCK_TX)
        entry.tx_hash_lock = LOCK_TX
        entry.expires_at = time.time() + 3600
        return entry


class TestReleasePassLockGate:
    def _run(self, monkeypatch, rpc):
        from agent_app.lifespan import _attestation_release_pass

        env = _PassEnv(monkeypatch, rpc)
        env.locked_entry()
        return env, _attestation_release_pass(env.escrow)

    def test_old_attestation_does_not_release(self, monkeypatch):
        """Attestation sealed BEFORE the lock → not this instance's proof →
        no release, and the row is NOT marked attested (expire may refund)."""
        rpc = _ListRPC(rows=[_attestation_row(JOB_TX, TASK_ID, height=3, tx_id=50)])
        env, result = self._run(monkeypatch, rpc)
        assert result.released == ()
        assert TASK_ID not in result.attested
        assert rpc.release_calls == []

    def test_post_lock_attestation_releases(self, monkeypatch):
        rpc = _ListRPC(rows=[_attestation_row(JOB_TX, TASK_ID, height=11, tx_id=42)])
        env, result = self._run(monkeypatch, rpc)
        assert TASK_ID in result.attested
        assert len(rpc.release_calls) == 1

    def test_unknown_lock_position_defers(self, monkeypatch):
        """Lock probe cannot order the lock → unknown, never 'before' —
        the entry is deferred (probe_failed) and nothing releases."""
        rpc = _ListRPC(
            rows=[_attestation_row(JOB_TX, TASK_ID, height=11, tx_id=42)],
            lock_probe=None,
        )
        rpc.lock_probe = None  # transaction_probe answers None → unknown
        env, result = self._run(monkeypatch, rpc)
        assert result.released == ()
        assert TASK_ID in result.probe_failed
        assert rpc.release_calls == []

    def test_dead_lock_does_not_defer(self, monkeypatch):
        """Provably dead lock (absent) → no attestation can bind, but the
        expire path must still see a proven absence — not a deferral."""
        rpc = _ListRPC(
            rows=[_attestation_row(JOB_TX, TASK_ID, height=11, tx_id=42)],
            lock_probe={"status": "absent", "state": "absent"},
        )
        env, result = self._run(monkeypatch, rpc)
        assert result.released == ()
        assert TASK_ID not in result.probe_failed
        assert TASK_ID not in result.attested

    def test_pending_lock_defers(self, monkeypatch):
        rpc = _ListRPC(
            rows=[_attestation_row(JOB_TX, TASK_ID, height=11, tx_id=42)],
            lock_probe={"state": "pending", "tx_hash": LOCK_TX},
        )
        env, result = self._run(monkeypatch, rpc)
        assert TASK_ID in result.probe_failed
        assert rpc.release_calls == []


# --------------------------------------------------------------------------- #
# Arm 4 — complete-path attestation binding
# --------------------------------------------------------------------------- #


class TestCompletePathBinding:
    @pytest.fixture
    def env(self, monkeypatch):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        from agent_app.routers import tasks as tasks_router

        escrow = PaymentEscrow()
        monkeypatch.setattr(state, "payment_escrow", escrow)
        monkeypatch.setattr(state, "task_distributor", MagicMock(submit_task=AsyncMock(return_value=True)))
        monkeypatch.setattr(settings, "task_payment_escrow_enabled", True)
        monkeypatch.setattr(settings, "agent_msg_signature_mode", "disabled")
        app = FastAPI()
        app.include_router(tasks_router.router, prefix="/v1")
        yield TestClient(app), escrow
        monkeypatch.setattr(state, "payment_escrow", None)

    def _entry(self, escrow: PaymentEscrow, agent: str):
        entry = escrow.create_escrow(task_id=TASK_ID, chain_id=CHAIN_ID, requester=BUYER, agent=agent, amount=100)
        escrow.lock(entry.escrow_id)
        entry.tx_hash_lock = LOCK_TX
        return entry

    def _signed_complete(self, agent_pk: str):
        from aitbc.crypto.crypto import sign_transaction_data

        signed_at = int(time.time())
        body = {"signed_at": signed_at, "job_tx_hash": JOB_TX}
        fields = {"action": "complete", "task_id": TASK_ID, "signed_at": signed_at, "amount_units": 0}
        body["signature"] = sign_transaction_data(fields, agent_pk)
        return body

    def test_predating_attestation_refused_409(self, env, monkeypatch):
        """job_tx_hash sealed BEFORE the escrow's lock cannot be this
        instance's completion proof — 409 before any release."""
        from aitbc.crypto.crypto import derive_ethereum_address, generate_ethereum_private_key

        pk = generate_ethereum_private_key()
        provider = derive_ethereum_address(pk)
        client, escrow = env
        self._entry(escrow, provider)
        row = _attestation_row(JOB_TX, TASK_ID, height=3, tx_id=50)
        row["payload"]["provider_address"] = provider
        rpc = _ListRPC(rows=[row])
        monkeypatch.setattr(state, "escrow_rpc", rpc)

        resp = client.post(f"/v1/tasks/{TASK_ID}/complete", json=self._signed_complete(pk))
        assert resp.status_code == 409
        assert "postdate" in resp.json()["detail"]
        assert rpc.release_calls == []

    def test_postdating_attestation_accepted(self, env, monkeypatch):
        from aitbc.crypto.crypto import derive_ethereum_address, generate_ethereum_private_key

        pk = generate_ethereum_private_key()
        provider = derive_ethereum_address(pk)
        client, escrow = env
        self._entry(escrow, provider)
        row = _attestation_row(JOB_TX, TASK_ID, height=11, tx_id=42)
        row["payload"]["provider_address"] = provider
        rpc = _ListRPC(rows=[row])
        monkeypatch.setattr(state, "escrow_rpc", rpc)

        resp = client.post(f"/v1/tasks/{TASK_ID}/complete", json=self._signed_complete(pk))
        assert resp.status_code == 200, resp.text
        assert len(rpc.release_calls) == 1
