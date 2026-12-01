"""#3387 pins — chain submitters must run OUTSIDE the manager lock.

The escrow manager's global RLock used to be held across the submitter
callback (a synchronous chain RPC with a ~15 s timeout) in
lock/release/refund/refund_orphaned and across the whole expire_stale
loop. One slow RPC froze every other manager operation — and every async
handler that touched the manager — for the duration. The manager now
claims under the lock, runs the RPC unlocked, and compare-and-commits.

These tests prove the submitter observes a FREE manager lock and that
unrelated manager reads proceed while an RPC is in flight.
"""

from __future__ import annotations

import threading
import time as _time

from aitbc.crypto.payment_escrow import EscrowStatus, PaymentEscrow

CHAIN_ID = "test-chain"
REQUESTER = "0x" + "aa" * 20
AGENT = "0x" + "bb" * 20


def _probe_lock_free(mgr: PaymentEscrow) -> bool:
    """True when another thread can take ``mgr._lock`` right now."""
    taken: list[bool] = []

    def _probe() -> None:
        with mgr._lock:
            taken.append(True)

    t = threading.Thread(target=_probe, daemon=True)
    t.start()
    t.join(2.0)
    return bool(taken)


def _escrow(mgr: PaymentEscrow, timeout: float = 3600.0):
    return mgr.create_escrow("t-3387", CHAIN_ID, REQUESTER, AGENT, amount=100, timeout=timeout)


def test_lock_submitter_runs_without_manager_lock() -> None:
    mgr = PaymentEscrow()
    entry = _escrow(mgr)
    seen: list[bool] = []

    def submitter(*_a):
        seen.append(_probe_lock_free(mgr))
        return "0x" + "11" * 32

    mgr.lock(entry.escrow_id, submitter=submitter)
    assert seen == [True]
    assert mgr.get_escrow(entry.escrow_id).status == EscrowStatus.LOCKED


def test_release_and_refund_submitters_run_without_manager_lock() -> None:
    for leg in ("release", "refund"):
        mgr = PaymentEscrow()
        entry = _escrow(mgr)
        mgr.lock(entry.escrow_id, submitter=lambda *_a: "0x" + "22" * 32)
        seen: list[bool] = []

        def submitter(*_a, _seen=seen, _mgr=mgr):
            _seen.append(_probe_lock_free(_mgr))
            return "0x" + "33" * 32

        getattr(mgr, leg)(entry.escrow_id, submitter=submitter)
        assert seen == [True], leg


def test_expire_stale_refund_submitter_runs_without_manager_lock() -> None:
    mgr = PaymentEscrow()
    entry = _escrow(mgr, timeout=60.0)
    entry.expires_at = _time.time() - 1  # already stale
    mgr.lock(entry.escrow_id, submitter=lambda *_a: "0x" + "44" * 32)
    seen: list[bool] = []

    def refund_submitter_for(_entry):
        def submitter(*_a):
            seen.append(_probe_lock_free(mgr))
            return "0x" + "55" * 32

        return submitter

    expired = mgr.expire_stale(refund_submitter_for=refund_submitter_for)
    assert [e.escrow_id for e in expired] == [entry.escrow_id]
    assert seen == [True]
    assert mgr.get_escrow(entry.escrow_id).status == EscrowStatus.REFUNDED


def test_manager_reads_proceed_during_slow_rpc() -> None:
    """A 15 s-class submitter must not freeze unrelated manager operations."""
    mgr = PaymentEscrow()
    entry = _escrow(mgr)
    mgr.lock(entry.escrow_id, submitter=lambda *_a: "0x" + "66" * 32)
    started = threading.Event()
    release = threading.Event()

    def slow_submitter(*_a):
        started.set()
        release.wait(10)
        return "0x" + "77" * 32

    t = threading.Thread(target=lambda: mgr.refund(entry.escrow_id, submitter=slow_submitter), daemon=True)
    t.start()
    assert started.wait(2.0)
    try:
        # The refund RPC is in flight; a manager read must return promptly.
        reads: list[object] = []
        reader = threading.Thread(target=lambda: reads.append(mgr.get_all_escrows()), daemon=True)
        reader.start()
        reader.join(2.0)
        assert reads, "manager read blocked behind the in-flight chain RPC"
    finally:
        release.set()
        t.join(5.0)
    assert mgr.get_escrow(entry.escrow_id).status == EscrowStatus.REFUNDED
