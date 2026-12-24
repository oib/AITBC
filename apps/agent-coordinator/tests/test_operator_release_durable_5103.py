"""#5103 (AUDIT-AC-OPERATOR-RELEASE-NOT-STORED-1) pins.

An operator release adjudication must be durable the moment it is made —
not only when the chain release happens to settle synchronously. Pre-fix
the decision was written after ``_run_release_translated`` returned, so the
202 in-flight path (chain admitted, not yet sealed) and every send failure
lost it: the expiry sweep then refunded the buyer against the operator's
adjudication. The done-when: after a dropped operator release the sweep
releases again and never refunds, and a late seal ends as ``released``.

Pin classes:
- P1-P5 defect pins — fail pre-fix, pass post-fix.
- C1-C4 controls — pass on both sides (pre-existing behavior preserved).
- S1 supersede pin — newest adjudication wins (feature pin: passes
  vacuously pre-fix because no intent existed at all).
"""

from __future__ import annotations

import os
import time
from unittest.mock import AsyncMock, MagicMock

import pytest

os.environ.setdefault("SECRET_KEY", "test-secret-key")
os.environ.setdefault("JWT_SECRET", "test-secret-for-agent-coordinator-tests" * 2)

pytest.importorskip("fastapi", reason="agent-coordinator app dependencies not installed")

from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from aitbc.crypto import EscrowStatus, PaymentEscrow  # noqa: E402

from agent_app import state  # noqa: E402
from agent_app.config import settings  # noqa: E402
from agent_app.lifespan import _escrow_sweep_once  # noqa: E402
from agent_app.routers import tasks as tasks_router  # noqa: E402

BUYER = "0x" + "aa" * 20
PROVIDER = "0x" + "bb" * 20
CHAIN_ID = "ait-test-chain"
LOCK_TX = "0x" + "11" * 32

INFLIGHT_PAYLOAD = {
    "success": False,
    "inflight": True,
    "tx_hash": "0x" + "cd" * 32,
    "settlement_status": "inflight",
    "released_amount": "0",
}
SUCCESS_PAYLOAD = {
    "success": True,
    "tx_hash": "0x" + "ef" * 32,
    "released_amount": "1.0",
}


class _ChainRPC:
    """ChainEscrowClient stand-in with programmable release answers."""

    def __init__(self):
        self.release_calls: list[dict] = []
        self.refund_calls: list[dict] = []
        self.release_answer: str = "inflight"  # inflight | success | error
        self.record: dict | None = None
        self.record_probe_fails = False

    def release(self, job_id, **kwargs):
        self.release_calls.append({"job_id": job_id, **kwargs})
        if self.release_answer == "inflight":
            return dict(INFLIGHT_PAYLOAD)
        if self.release_answer == "success":
            return dict(SUCCESS_PAYLOAD)
        raise RuntimeError("node unreachable")

    def refund(self, job_id, *, reason="timeout"):
        self.refund_calls.append({"job_id": job_id, "reason": reason})
        return "0x" + "99" * 32

    def get_escrow_record(self, job_id):
        if self.record_probe_fails:
            from agent_app.services.chain_escrow import EscrowRPCError

            raise EscrowRPCError("probe unreachable")
        return self.record

    def list_transactions(self, *, transaction_type, job_id, chain_id=None, limit=50, before_id=None):
        return []

    def transaction_probe(self, tx_hash, chain_id=None):
        return {"status": "confirmed", "block_height": 5, "transaction_id": 1, "tx_hash": tx_hash}

    def transaction_status(self, tx_hash, chain_id=None):
        return None


@pytest.fixture
def env(monkeypatch):
    """Route+sweep harness: real PaymentEscrow, on-chain rows, fake node."""
    escrow = PaymentEscrow()
    rpc = _ChainRPC()
    fake_state = MagicMock()
    fake_state.task_distributor = MagicMock()
    fake_state.task_distributor.submit_task = AsyncMock(return_value=True)
    fake_state.payment_escrow = escrow
    fake_state.escrow_rpc = rpc
    fake_state.load_balancer = None
    app = FastAPI()
    app.include_router(tasks_router.router, prefix="/v1")
    monkeypatch.setattr(tasks_router, "state", fake_state)
    monkeypatch.setattr(state, "payment_escrow", escrow)
    monkeypatch.setattr(state, "escrow_rpc", rpc)
    monkeypatch.setattr(state, "load_balancer", None)
    monkeypatch.setattr(settings, "agent_msg_signature_mode", "disabled")
    monkeypatch.setattr(settings, "task_payment_escrow_enabled", True)
    monkeypatch.setattr(settings, "task_payment_attest_release_enabled", True)
    return TestClient(app), escrow, rpc


def _locked_onchain(escrow: PaymentEscrow, task_id: str, *, expired: bool = False, amount: int = 100):
    entry = escrow.create_escrow(task_id=task_id, chain_id=CHAIN_ID, requester=BUYER, agent=PROVIDER, amount=amount)
    escrow.lock(entry.escrow_id, submitter=lambda *_a: LOCK_TX)
    entry.tx_hash_lock = LOCK_TX
    entry.expires_at = time.time() + (-60.0 if expired else 3600.0)
    return entry


def _matching_record(amount_units: int = 100, **over):
    from aitbc.utils.units import units_to_ait

    record = {
        "buyer": BUYER,
        "provider": PROVIDER,
        "amount": str(units_to_ait(amount_units)),
        "lock_tx_hash": LOCK_TX,
        "state": "locked",
    }
    record.update(over)
    return record


def _sweep(escrow):
    return _escrow_sweep_once(escrow)


# ---------------------------------------------------------------- defect pins


class TestOperatorDecisionDurable:
    def test_inflight_release_stores_operator_decision(self, env):
        """P1 — a 202 in-flight answer must still carry the operator's decision
        on the row. Pre-fix the write happened only after a settled release."""
        client, escrow, rpc = env
        rpc.release_answer = "inflight"
        entry = _locked_onchain(escrow, "t-p1")

        resp = client.post(f"/v1/tasks/escrow/{entry.escrow_id}/release", json={"reason": "reviewed delivery"})
        assert resp.status_code == 202, resp.text

        after = escrow.get_escrow(entry.escrow_id)
        assert after.metadata.get("operator_release_reason") == "reviewed delivery"
        assert after.metadata.get("operator_release_at")

    def test_dropped_release_never_refunded_by_sweep(self, env):
        """P2 — the audit's core repro: an expired row carrying the operator
        release intent must never enter the refund path."""
        client, escrow, rpc = env
        rpc.release_answer = "inflight"
        entry = _locked_onchain(escrow, "t-p2")
        resp = client.post(f"/v1/tasks/escrow/{entry.escrow_id}/release", json={"reason": "adjudicated"})
        assert resp.status_code == 202, resp.text

        # The release tx drops out of the pool; the row expires; the sweep runs.
        entry.expires_at = time.time() - 60.0
        rpc.release_answer = "error"  # node flaky — worst case for the sweep
        expired = _sweep(escrow)

        after = escrow.get_escrow(entry.escrow_id)
        assert after.status != EscrowStatus.REFUNDED, "operator-adjudicated row was refunded"
        assert entry.escrow_id not in [e.escrow_id for e in expired] or after.status != EscrowStatus.REFUNDED

    def test_sweep_redrives_release_after_drop(self, env):
        """P3 — the sweep finishes the operator's decision: a fresh release
        submit happens for an intent-carrying row."""
        client, escrow, rpc = env
        rpc.release_answer = "inflight"
        entry = _locked_onchain(escrow, "t-p3")
        client.post(f"/v1/tasks/escrow/{entry.escrow_id}/release", json={"reason": "adjudicated"})
        calls_at_send = len(rpc.release_calls)
        assert calls_at_send >= 1

        entry.expires_at = time.time() - 60.0
        rpc.release_answer = "success"  # the drop is dead; the re-drive seals
        _sweep(escrow)

        assert len(rpc.release_calls) > calls_at_send, "sweep never re-drove the operator release"
        after = escrow.get_escrow(entry.escrow_id)
        assert after.status == EscrowStatus.RELEASED

    def test_late_seal_adopted_released(self, env):
        """P4 — the chain already shows the release: the sweep adopts it
        instead of refunding or re-sending. Done-when: a late seal ends released."""
        client, escrow, rpc = env
        rpc.release_answer = "inflight"
        entry = _locked_onchain(escrow, "t-p4")
        client.post(f"/v1/tasks/escrow/{entry.escrow_id}/release", json={"reason": "adjudicated"})

        # The in-flight leg sealed while nobody retried; the record proves it.
        entry.expires_at = time.time() - 60.0
        rpc.record = _matching_record(released_at=123456.0, release_tx_hash="0x" + "cd" * 32)
        calls_before = len(rpc.release_calls)
        _sweep(escrow)

        after = escrow.get_escrow(entry.escrow_id)
        assert after.status == EscrowStatus.RELEASED, f"late seal not adopted: {after.status}"
        assert len(rpc.release_calls) == calls_before, "adoption must not re-send what the chain already shows"
        assert not rpc.refund_calls

    def test_end_to_end_audit_shape(self, env):
        """P5 — the audit matrix row verbatim: 202, dropped, then expired —
        the sweep releases, never refunds."""
        client, escrow, rpc = env
        rpc.release_answer = "inflight"
        entry = _locked_onchain(escrow, "t-p5")
        resp = client.post(f"/v1/tasks/escrow/{entry.escrow_id}/release", json={"reason": "operator override"})
        assert resp.status_code == 202

        entry.expires_at = time.time() - 60.0
        rpc.release_answer = "success"
        expired = _sweep(escrow)

        after = escrow.get_escrow(entry.escrow_id)
        assert after.status == EscrowStatus.RELEASED
        assert not rpc.refund_calls, "refund must never fire for an operator-adjudicated row"
        assert all(e.escrow_id != entry.escrow_id for e in expired)


# ------------------------------------------------------------------- controls


class TestPreExistingBehavior:
    def test_immediate_seal_control(self, env):
        """C1 — a synchronously sealing release settles with the reason stored."""
        client, escrow, rpc = env
        rpc.release_answer = "success"
        entry = _locked_onchain(escrow, "t-c1")
        resp = client.post(f"/v1/tasks/escrow/{entry.escrow_id}/release", json={"reason": "reviewed"})
        assert resp.status_code == 200, resp.text
        after = escrow.get_escrow(entry.escrow_id)
        assert after.status == EscrowStatus.RELEASED
        assert after.metadata.get("operator_release_reason") == "reviewed"

    def test_plain_expired_row_still_refunds(self, env):
        """C2 — an expired row with NO operator intent refunds exactly as before."""
        client, escrow, rpc = env
        entry = _locked_onchain(escrow, "t-c2", expired=True)
        expired = _sweep(escrow)
        after = escrow.get_escrow(entry.escrow_id)
        assert after.status == EscrowStatus.REFUNDED
        assert any(e.escrow_id == entry.escrow_id for e in expired)

    def test_probe_failure_defers_everything(self, env):
        """C3 — a chain probe that cannot answer defers: no refund, no release,
        no adoption this pass. Vacuously true pre-fix (no pass exists)."""
        client, escrow, rpc = env
        rpc.release_answer = "inflight"
        entry = _locked_onchain(escrow, "t-c3")
        client.post(f"/v1/tasks/escrow/{entry.escrow_id}/release", json={"reason": "adjudicated"})
        entry.expires_at = time.time() - 60.0
        rpc.record_probe_fails = True
        rpc.release_answer = "error"
        calls_before = len(rpc.release_calls)
        _sweep(escrow)
        after = escrow.get_escrow(entry.escrow_id)
        assert after.status == EscrowStatus.LOCKED
        assert len(rpc.release_calls) == calls_before

    def test_attested_row_still_releases(self, env):
        """C4 — the attestation path is unaffected by the operator machinery."""
        client, escrow, rpc = env
        entry = _locked_onchain(escrow, "t-c4", expired=True)
        rpc.rows = []
        rpc.release_answer = "success"

        # attestation row discovered by job id
        attest_row = {
            "tx_hash": "0x" + "ab" * 32,
            "transaction_id": 42,
            "block_height": 11,
            "sender": BUYER,
            "type": "GPU_MARKET",
            "status": "confirmed",
            "payload": {
                "action": "software_job",
                "status": "completed",
                "job_id": "t-c4",
                "result_hash": "0x" + "cd" * 32,
                "buyer_address": BUYER,
                "provider_address": PROVIDER,
                "actual_cost": "1",
            },
        }
        rpc.list_transactions = lambda *, transaction_type, job_id, **kw: [attest_row] if job_id == "t-c4" else []
        _sweep(escrow)
        after = escrow.get_escrow(entry.escrow_id)
        assert after.status == EscrowStatus.RELEASED
        assert not rpc.refund_calls


# ------------------------------------------------------------------ supersede


class TestNewestAdjudicationWins:
    def test_operator_refund_supersedes_release_intent(self, env):
        """S1 — an operator refund after a release intent clears the intent:
        the sweep must not re-drive a release the operator has since overruled.
        Feature pin — vacuously true pre-fix (no intent existed to clear)."""
        client, escrow, rpc = env
        rpc.release_answer = "inflight"
        entry = _locked_onchain(escrow, "t-s1")
        client.post(f"/v1/tasks/escrow/{entry.escrow_id}/release", json={"reason": "first adjudication"})

        resp = client.post(f"/v1/tasks/escrow/{entry.escrow_id}/refund", json={"reason": "operator rethought"})
        assert resp.status_code == 200, resp.text
        after = escrow.get_escrow(entry.escrow_id)
        assert after.status == EscrowStatus.REFUNDED
        assert not after.metadata.get("operator_release_reason"), "stale release intent survived the refund"
