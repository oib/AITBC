"""#3455: a persistently failing attestation probe must surface, not strand silently.

An expired on-chain escrow whose ``find_sealed_attestation`` probe keeps
raising has its refund deferred every sweep — ``probe_failed`` keeps it out
of ``expire_stale`` forever, so the buyer's AIT stays locked with no counter,
no review flag, no ERROR log and no metric. The pass now counts consecutive
probe failures per entry; after ``_ATTESTATION_PROBE_FLAG_AFTER`` (5) it
stamps ``unpaid_work_review=attestation_probe_failing`` + an ERROR log +
``escrow_attestation_probe_failures_total``, still never refunding on an
unknown answer. A successful probe resets the streak and clears its own
flag.
"""

from __future__ import annotations

import logging
import os
import time

import pytest

os.environ.setdefault("SECRET_KEY", "test-secret-key")
os.environ.setdefault("JWT_SECRET", "test-secret-for-agent-coordinator-tests" * 2)

pytest.importorskip("fastapi", reason="agent-coordinator app dependencies not installed")

from agent_app import lifespan, state  # noqa: E402
from agent_app.config import settings  # noqa: E402
from agent_app.lifespan import _attestation_release_pass  # noqa: E402
from agent_app.monitoring.prometheus_metrics import performance_monitor  # noqa: E402

from aitbc.crypto import EscrowStatus, PaymentEscrow  # noqa: E402

BUYER = "0xBuyer"
PROVIDER = "0xProvider"
CHAIN_ID = "ait-test-chain"
JOB_TX = "0x" + "ab" * 32


class _ChainRPC:
    def __init__(self, probe_fails: bool = False):
        self.probe_fails = probe_fails
        self.release_calls: list[dict] = []
        self.refund_calls: list[dict] = []

    def list_transactions(self, *, transaction_type, job_id, chain_id=None, limit=50, before_id=None):
        if self.probe_fails:
            return None
        return []

    def transaction_probe(self, tx_hash, chain_id=None):
        # #3382: the attestation pass probes the escrow's own lock hash for
        # its seal position — answer a sealed lock predating the attestations.
        return {"status": "confirmed", "block_height": 5, "transaction_id": 1, "tx_hash": tx_hash}

    def transaction_status(self, tx_hash, chain_id=None):
        return None

    def release(self, job_id, **kwargs):
        self.release_calls.append({"job_id": job_id, **kwargs})
        return {"tx_hash": "0x" + "ef" * 32}

    def refund(self, job_id, *, reason="timeout"):
        self.refund_calls.append({"job_id": job_id, "reason": reason})
        return "0x" + "99" * 32


@pytest.fixture
def env(monkeypatch):
    escrow = PaymentEscrow()
    rpc = _ChainRPC(probe_fails=True)
    monkeypatch.setattr(state, "payment_escrow", escrow)
    monkeypatch.setattr(state, "escrow_rpc", rpc)
    monkeypatch.setattr(state, "load_balancer", None)
    monkeypatch.setattr(settings, "task_payment_attest_release_enabled", True)
    monkeypatch.setattr(settings, "task_payment_attest_release_batch_size", 25)
    return escrow, rpc


def _expired_locked(escrow: PaymentEscrow, task_id: str):
    entry = escrow.create_escrow(task_id=task_id, chain_id=CHAIN_ID, requester=BUYER, agent=PROVIDER, amount=100)
    escrow.lock(entry.escrow_id, submitter=lambda *_a: "0x" + "11" * 32)
    entry.tx_hash_lock = "0x" + "11" * 32
    entry.expires_at = time.time() - 10  # already expired — refund candidate
    return entry


def _metric_value() -> float:
    return performance_monitor.registry.counter(
        "escrow_attestation_probe_failures_total", "Attestation probe failures deferring escrow refunds"
    ).get_value()


def test_failures_counted_and_flagged_after_threshold(env, caplog):
    escrow, _rpc = env
    entry = _expired_locked(escrow, "t-fail")

    for expected in range(1, lifespan._ATTESTATION_PROBE_FLAG_AFTER):
        result = _attestation_release_pass(escrow)
        assert result.probe_failed == frozenset({"t-fail"})
        assert entry.metadata["attestation_probe_failures"] == expected
        assert "unpaid_work_review" not in entry.metadata

    with caplog.at_level(logging.ERROR, logger="agent_app.lifespan"):
        result = _attestation_release_pass(escrow)
    assert result.probe_failed == frozenset({"t-fail"})
    assert entry.metadata["attestation_probe_failures"] == lifespan._ATTESTATION_PROBE_FLAG_AFTER
    assert entry.metadata["unpaid_work_review"] == "attestation_probe_failing"
    assert entry.metadata["unpaid_work_flagged_at"]
    assert entry.status == EscrowStatus.LOCKED  # still never refunded on unknown
    assert any("attestation probe has failed" in r.getMessage() for r in caplog.records)


def test_probe_failures_increment_metric(env):
    escrow, _rpc = env
    _expired_locked(escrow, "t-metric")
    before = _metric_value()
    _attestation_release_pass(escrow)
    assert _metric_value() == before + 1


def test_successful_probe_resets_streak_and_clears_flag(env):
    escrow, rpc = env
    entry = _expired_locked(escrow, "t-heal")
    for _ in range(lifespan._ATTESTATION_PROBE_FLAG_AFTER):
        _attestation_release_pass(escrow)
    assert entry.metadata["unpaid_work_review"] == "attestation_probe_failing"

    rpc.probe_fails = False  # chain readable again, proven no attestation
    _attestation_release_pass(escrow)
    assert "attestation_probe_failures" not in entry.metadata
    assert "unpaid_work_review" not in entry.metadata
    assert "unpaid_work_flagged_at" not in entry.metadata
