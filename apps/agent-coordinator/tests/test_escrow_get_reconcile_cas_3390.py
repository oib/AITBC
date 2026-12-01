"""#3390 pins: escrow reconcile verdicts must apply through the attempt-scoped CAS.

``GET /tasks/escrow/{id}`` and ``GET /tasks/{id}/escrow`` (and the 60 s
lifespan sweep) probed the chain for a dead lock/settle tx and then wrote
``entry.status`` on the shared hot-cache object — outside the manager lock
and without the #3035 attempt check. A stale "rejected" verdict for an old
settle tx could demote a NEWER RELEASED/REFUNDED attempt back to LOCKED
while its replacement tx was still live, and a dead-lock verdict could
stamp REJECTED over a row that had just settled.

The fix keeps the probe outside the lock (chain RPC must never run under
``mgr._lock``) but lands every verdict — flip or #3453 seal stamp — through
``demote_unsealed_settle`` / ``stamp_terminal`` / ``apply_lock_tx_probe``,
all of which compare the recorded attempt hash under the lock. These pins
inject the competing transition *inside* the RPC handler — exactly the
probe/apply gap — so the verdict is proven stale before it is applied.
"""

from __future__ import annotations

import os
from types import SimpleNamespace

import pytest

os.environ.setdefault("SECRET_KEY", "test-secret-key")
os.environ.setdefault("JWT_SECRET", "test-secret-for-agent-coordinator-tests" * 2)

pytest.importorskip("fastapi", reason="agent-coordinator app dependencies not installed")

import httpx  # noqa: E402

from agent_app.routers import tasks as tasks_router  # noqa: E402
from agent_app.services.chain_escrow import ChainEscrowClient  # noqa: E402

from aitbc.crypto import PaymentEscrow  # noqa: E402
from aitbc.crypto.payment_escrow import EscrowStatus  # noqa: E402

CHAIN_ID = "ait-test-chain"
LOCK_TX = "0x" + "aa" * 32
RELEASE_TX_1 = "0x" + "bb" * 32
RELEASE_TX_2 = "0x" + "dd" * 32
REFUND_TX_1 = "0x" + "cc" * 32
REFUND_TX_2 = "0x" + "ee" * 32
REJECTED = {"status": "rejected", "rejected_reason": "Invalid nonce for 0xAgent"}
SEALED = {"status": "confirmed", "block_height": 4321}


def _released_entry(escrow: PaymentEscrow, task_id: str = "task-3390-rel"):
    entry = escrow.create_escrow(task_id=task_id, chain_id=CHAIN_ID, requester="0xBuyer", agent="0xAgent", amount=100, fee=1)
    escrow.lock(entry.escrow_id, submitter=lambda *_a: LOCK_TX)
    escrow.release(entry.escrow_id, submitter=lambda *_a: RELEASE_TX_1)
    return entry


def _refunded_entry(escrow: PaymentEscrow, task_id: str = "task-3390-ref"):
    entry = escrow.create_escrow(task_id=task_id, chain_id=CHAIN_ID, requester="0xBuyer", agent="0xAgent", amount=100, fee=1)
    escrow.lock(entry.escrow_id, submitter=lambda *_a: LOCK_TX)
    escrow.refund(entry.escrow_id, submitter=lambda *_a: REFUND_TX_1)
    return entry


def _locked_entry(escrow: PaymentEscrow, task_id: str = "task-3390-lock"):
    entry = escrow.create_escrow(task_id=task_id, chain_id=CHAIN_ID, requester="0xBuyer", agent="0xAgent", amount=100, fee=1)
    escrow.lock(entry.escrow_id, submitter=lambda *_a: LOCK_TX)
    return entry


def _client(handler) -> ChainEscrowClient:
    return ChainEscrowClient("http://rpc.test", transport=httpx.MockTransport(handler))


def _wire(monkeypatch, escrow: PaymentEscrow, client: ChainEscrowClient) -> None:
    """Point the router helpers at this manager + RPC client."""
    monkeypatch.setattr(tasks_router, "state", SimpleNamespace(payment_escrow=escrow, escrow_rpc=client))


class TestStaleSettleVerdictLosesTheCAS:
    """The auditor's race: probe sees old attempt rejected; a replacement
    settle lands before the verdict applies. The CAS must refuse."""

    def test_stale_release_verdict_keeps_newer_release(self, monkeypatch):
        escrow = PaymentEscrow()
        entry = _released_entry(escrow)

        def handler(request: httpx.Request) -> httpx.Response:
            # Concurrent settle cycle inside the probe window: demote the
            # RELEASED/R1 row, then re-release with replacement tx R2.
            escrow.demote_unsealed_settle(
                entry,
                expected_status=EscrowStatus.RELEASED,
                expected_settle_tx_hash=RELEASE_TX_1,
                reason="probe-window demote",
            )
            escrow.release(entry.escrow_id, submitter=lambda *_a: RELEASE_TX_2)
            return httpx.Response(200, json=REJECTED)

        _wire(monkeypatch, escrow, _client(handler))
        tasks_router._reconcile_entry_settlement(entry)

        assert entry.status == EscrowStatus.RELEASED
        assert entry.tx_hash_release == RELEASE_TX_2
        assert entry.released_at is not None
        assert "release_rejected_reason" not in entry.metadata

    def test_stale_refund_verdict_keeps_newer_refund(self, monkeypatch):
        escrow = PaymentEscrow()
        entry = _refunded_entry(escrow)

        def handler(request: httpx.Request) -> httpx.Response:
            escrow.demote_unsealed_settle(
                entry,
                expected_status=EscrowStatus.REFUNDED,
                expected_settle_tx_hash=REFUND_TX_1,
                reason="probe-window demote",
            )
            escrow.refund(entry.escrow_id, submitter=lambda *_a: REFUND_TX_2)
            return httpx.Response(200, json=REJECTED)

        _wire(monkeypatch, escrow, _client(handler))
        tasks_router._reconcile_entry_settlement(entry)

        assert entry.status == EscrowStatus.REFUNDED
        assert entry.tx_hash_refund == REFUND_TX_2
        assert "refund_rejected_reason" not in entry.metadata

    def test_stale_lock_verdict_cannot_reject_a_settled_row(self, monkeypatch):
        """A dead-lock verdict for L1 must not stamp REJECTED over a row
        that settled RELEASED while the probe was in flight."""
        escrow = PaymentEscrow()
        entry = _locked_entry(escrow)

        def handler(request: httpx.Request) -> httpx.Response:
            escrow.release(entry.escrow_id, submitter=lambda *_a: RELEASE_TX_2)
            return httpx.Response(200, json=REJECTED)

        _wire(monkeypatch, escrow, _client(handler))
        tasks_router._reconcile_entry_lock(entry)

        assert entry.status == EscrowStatus.RELEASED
        assert entry.tx_hash_release == RELEASE_TX_2
        assert "lock_rejected_reason" not in entry.metadata


class TestStaleSealStampLosesTheCAS:
    """#3453 stamps are verdicts too — a sealed probe for attempt N must not
    stamp attempt N+1, or the new attempt escapes re-probing forever."""

    def test_release_seal_stamp_skips_replacement_attempt(self, monkeypatch):
        escrow = PaymentEscrow()
        entry = _released_entry(escrow)

        def handler(request: httpx.Request) -> httpx.Response:
            escrow.demote_unsealed_settle(
                entry,
                expected_status=EscrowStatus.RELEASED,
                expected_settle_tx_hash=RELEASE_TX_1,
                reason="probe-window demote",
            )
            escrow.release(entry.escrow_id, submitter=lambda *_a: RELEASE_TX_2)
            return httpx.Response(200, json=SEALED)

        _wire(monkeypatch, escrow, _client(handler))
        tasks_router._reconcile_entry_settlement(entry)

        assert entry.status == EscrowStatus.RELEASED
        assert entry.tx_hash_release == RELEASE_TX_2
        # No stamp for the stale hash — R2 must be probed on the next pass.
        assert "release_tx_confirmed" not in entry.metadata

    def test_lock_seal_stamp_skips_replacement_hash(self, monkeypatch):
        escrow = PaymentEscrow()
        entry = _locked_entry(escrow)

        def handler(request: httpx.Request) -> httpx.Response:
            # Replacement lock attempt recorded mid-probe.
            entry.tx_hash_lock = "0x" + "ff" * 32
            return httpx.Response(200, json=SEALED)

        _wire(monkeypatch, escrow, _client(handler))
        tasks_router._reconcile_entry_lock(entry)

        assert entry.status == EscrowStatus.LOCKED
        assert "lock_tx_confirmed" not in entry.metadata


class TestReconcileStillAppliesOnMatchingAttempt:
    """Guard pins: when the probed attempt IS the live one, the verdict
    lands exactly as before."""

    def test_rejected_release_demotes_to_locked(self, monkeypatch):
        escrow = PaymentEscrow()
        entry = _released_entry(escrow)
        released_at = entry.released_at
        assert released_at is not None

        _wire(monkeypatch, escrow, _client(lambda _r: httpx.Response(200, json=REJECTED)))
        tasks_router._reconcile_entry_settlement(entry)

        assert entry.status == EscrowStatus.LOCKED
        assert entry.released_at is None
        assert entry.metadata["release_rejected_reason"] == REJECTED["rejected_reason"]
        # Dead hash kept for audit; the demote stamps its own evidence too.
        assert entry.tx_hash_release == RELEASE_TX_1
        assert entry.metadata["settle_demoted_reason"] == REJECTED["rejected_reason"]

    def test_rejected_lock_flips_to_rejected(self, monkeypatch):
        escrow = PaymentEscrow()
        entry = _locked_entry(escrow)

        _wire(monkeypatch, escrow, _client(lambda _r: httpx.Response(200, json=REJECTED)))
        tasks_router._reconcile_entry_lock(entry)

        assert entry.status == EscrowStatus.REJECTED
        assert entry.metadata["lock_rejected_reason"] == REJECTED["rejected_reason"]
        assert entry.tx_hash_lock == LOCK_TX

    def test_sealed_release_stamps_confirmed(self, monkeypatch):
        escrow = PaymentEscrow()
        entry = _released_entry(escrow)

        _wire(monkeypatch, escrow, _client(lambda _r: httpx.Response(200, json=SEALED)))
        tasks_router._reconcile_entry_settlement(entry)

        assert entry.status == EscrowStatus.RELEASED
        assert entry.metadata["release_tx_confirmed"] == RELEASE_TX_1
