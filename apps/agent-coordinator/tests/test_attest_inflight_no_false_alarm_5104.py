"""#5104 pins — an in-flight release is not a failed release.

The audit repro: the attestation sweep's ``_attestation_release_entry``
catches every exception — including ``EscrowReleaseInflight``, the chain's
normal "admitted, waiting for the block" answer (#4506). Each pass counts
it as a failure in ``attestation_release_attempts``; after 5 passes (~5
minutes of block delay) the row is flagged ``attested_release_failing``
and an ERROR "UNPAID-WORK-RISK … release has failed N times" is logged —
although nothing failed. The false alarm lands on the one message that
should mean unpaid work.

The fix handles the in-flight answer separately: it is neither success
nor failure, so it must not count toward the failure alarm. The row stays
LOCKED, the in-flight leg's hash is recorded as evidence, and the next
pass re-drives (the chain dedups to the same leg — the audit's self-
healing shape). A genuinely refused release still counts and flags
exactly as before.

Done when (byte-for-byte): a release that waits 10 minutes for a block
raises no UNPAID-WORK-RISK line, and one that is really refused still
does.
"""

from __future__ import annotations

import logging
import os
import time

import pytest

os.environ.setdefault("SECRET_KEY", "test-secret-key")
os.environ.setdefault("JWT_SECRET", "test-secret-for-agent-coordinator-tests" * 2)

pytest.importorskip("fastapi", reason="agent-coordinator app dependencies not installed")

from aitbc.crypto import EscrowStatus, PaymentEscrow  # noqa: E402

from agent_app import state  # noqa: E402
from agent_app.config import settings  # noqa: E402
from agent_app.lifespan import _attestation_release_pass  # noqa: E402

BUYER = "0xBuyer"
PROVIDER = "0xProvider"
JOB_TX = "0x" + "ab" * 32
INFLIGHT_TX = "0x" + "e5" * 32
CHAIN_ID = "ait-test-chain"


def _attestation_row(task_id: str, *, tx_hash: str = JOB_TX, actual_cost: str = "1") -> dict:
    payload = {
        "action": "software_job",
        "status": "completed",
        "job_id": task_id,
        "result_hash": "0x" + "cd" * 32,
        "buyer_address": BUYER,
        "provider_address": PROVIDER,
        "actual_cost": actual_cost,
    }
    return {
        "transaction_id": 42,
        "tx_hash": tx_hash,
        "block_height": 11,
        "sender": BUYER,
        "type": "GPU_MARKET",
        "status": "confirmed",
        "payload": payload,
    }


class _ChainRPC:
    def __init__(self, rows=None):
        self.rows = rows if rows is not None else []
        self.release_calls: list[dict] = []

    def list_transactions(self, *, transaction_type, job_id, chain_id=None, limit=50, before_id=None):
        return [r for r in self.rows if (r.get("payload") or {}).get("job_id") == job_id]

    def transaction_probe(self, tx_hash, chain_id=None):
        return {"status": "confirmed", "block_height": 5, "transaction_id": 1, "tx_hash": tx_hash}

    def transaction_status(self, tx_hash, chain_id=None):
        return None

    def get_escrow_record(self, job_id):
        return None

    def release(self, job_id, **kwargs):
        self.release_calls.append({"job_id": job_id, **kwargs})
        return {"tx_hash": "0x" + "ef" * 32}

    def refund(self, job_id, *, reason="timeout"):
        return "0x" + "99" * 32


@pytest.fixture
def env(monkeypatch):
    escrow = PaymentEscrow()
    rpc = _ChainRPC()
    monkeypatch.setattr(state, "payment_escrow", escrow)
    monkeypatch.setattr(state, "escrow_rpc", rpc)
    monkeypatch.setattr(state, "load_balancer", None)
    monkeypatch.setattr(settings, "task_payment_attest_release_enabled", True)
    monkeypatch.setattr(settings, "task_payment_attest_release_batch_size", 25)
    return escrow, rpc


def _locked(escrow: PaymentEscrow, task_id: str, *, amount: int = 100):
    entry = escrow.create_escrow(
        task_id=task_id,
        chain_id=CHAIN_ID,
        requester=BUYER,
        agent=PROVIDER,
        amount=amount,
    )
    escrow.lock(entry.escrow_id, submitter=lambda *_a: "0x" + "11" * 32)
    entry.tx_hash_lock = "0x" + "11" * 32
    entry.expires_at = time.time() + 3600.0
    return entry


def _inflight(job_id, **kwargs):
    return {"inflight": True, "tx_hash": INFLIGHT_TX, "success": False}


def _unpaid_risk_lines(caplog):
    return [r for r in caplog.records if "UNPAID-WORK-RISK" in r.getMessage()]


class TestInflightIsNotFailure:
    """ATTACK — the audit's done-when, byte-for-byte."""

    def test_inflight_ten_passes_no_unpaid_work_risk(self, env, monkeypatch, caplog):
        """A release that waits 10 minutes for a block raises no
        UNPAID-WORK-RISK line. 10 passes ≈ the audit's '5 passes about 5
        minutes' doubled — comfortably past the old false-alarm bound."""
        escrow, rpc = env
        rpc.rows = [_attestation_row("t-inf")]
        monkeypatch.setattr(rpc, "release", _inflight)
        entry = _locked(escrow, "t-inf")

        with caplog.at_level(logging.DEBUG):
            for _ in range(10):
                _attestation_release_pass(escrow)

        assert entry.status == EscrowStatus.LOCKED
        assert _unpaid_risk_lines(caplog) == []
        assert "unpaid_work_review" not in entry.metadata

    def test_inflight_never_counts_release_attempts(self, env, monkeypatch):
        """The in-flight answer is neither success nor failure — it must not
        accumulate in ``attestation_release_attempts`` at all."""
        escrow, rpc = env
        rpc.rows = [_attestation_row("t-cnt")]
        monkeypatch.setattr(rpc, "release", _inflight)
        entry = _locked(escrow, "t-cnt")

        for _ in range(6):
            _attestation_release_pass(escrow)

        assert "attestation_release_attempts" not in entry.metadata
        assert "attestation_release_error" not in entry.metadata

    def test_inflight_records_evidence_hash(self, env, monkeypatch):
        """Observability: the in-flight leg's hash lands on the row so the
        operator can trace the mutation the chain already admitted."""
        escrow, rpc = env
        rpc.rows = [_attestation_row("t-ev")]
        monkeypatch.setattr(rpc, "release", _inflight)
        entry = _locked(escrow, "t-ev")

        _attestation_release_pass(escrow)

        assert entry.metadata.get("attestation_release_inflight_tx_hash") == INFLIGHT_TX

    def test_inflight_then_sealed_releases_clean(self, env, monkeypatch, caplog):
        """The self-healing shape: in-flight passes then a seal — the row
        releases with no alarm ever raised and no stale evidence left."""
        escrow, rpc = env
        rpc.rows = [_attestation_row("t-heal")]
        monkeypatch.setattr(rpc, "release", _inflight)
        entry = _locked(escrow, "t-heal")

        with caplog.at_level(logging.DEBUG):
            for _ in range(5):
                _attestation_release_pass(escrow)
            assert entry.status == EscrowStatus.LOCKED

            monkeypatch.setattr(rpc, "release", _ChainRPC().release)
            # rebind the call log on the real answer
            monkeypatch.setattr(
                rpc,
                "release",
                lambda job_id, **kw: (rpc.release_calls.append({"job_id": job_id, **kw}), {"tx_hash": "0x" + "ef" * 32})[1],
            )
            _attestation_release_pass(escrow)

        assert entry.status == EscrowStatus.RELEASED
        assert _unpaid_risk_lines(caplog) == []
        assert "attestation_release_attempts" not in entry.metadata
        assert "attestation_release_inflight_tx_hash" not in entry.metadata

    def test_inflight_redrives_every_pass(self, env, monkeypatch):
        """The retry posture is unchanged: every pass re-drives the release
        (the chain dedups to the same in-flight leg)."""
        escrow, rpc = env
        rpc.rows = [_attestation_row("t-redrive")]
        calls: list[dict] = []

        def _rec(job_id, **kwargs):
            calls.append({"job_id": job_id, **kwargs})
            return {"inflight": True, "tx_hash": INFLIGHT_TX, "success": False}

        monkeypatch.setattr(rpc, "release", _rec)
        _locked(escrow, "t-redrive")

        for _ in range(4):
            _attestation_release_pass(escrow)

        assert len(calls) == 4


class TestRealFailureUnchanged:
    """CONTROL — a genuinely refused release still counts, flags, alarms."""

    def test_real_refusal_still_counts_and_alarms(self, env, monkeypatch, caplog):
        escrow, rpc = env
        rpc.rows = [_attestation_row("t-real")]

        def _boom(job_id, **kwargs):
            raise RuntimeError("chain unreachable")

        monkeypatch.setattr(rpc, "release", _boom)
        entry = _locked(escrow, "t-real")

        with caplog.at_level(logging.DEBUG):
            for _ in range(5):
                _attestation_release_pass(escrow)

        assert entry.status == EscrowStatus.LOCKED
        assert entry.metadata["attestation_release_attempts"] == 5
        assert entry.metadata["unpaid_work_review"] == "attested_release_failing"
        assert any("release has failed" in r.getMessage() for r in _unpaid_risk_lines(caplog))

    def test_sealed_first_pass_releases_no_alarm(self, env, caplog):
        escrow, rpc = env
        rpc.rows = [_attestation_row("t-ok")]
        entry = _locked(escrow, "t-ok")

        with caplog.at_level(logging.DEBUG):
            _attestation_release_pass(escrow)

        assert entry.status == EscrowStatus.RELEASED
        assert _unpaid_risk_lines(caplog) == []
