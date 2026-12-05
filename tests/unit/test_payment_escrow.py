"""Unit tests for aitbc.crypto.payment_escrow (v0.6.5 §A2).

Covers the full escrow lifecycle (PENDING → LOCKED → RELEASED/REFUNDED),
callback wiring, expiry/refund, and lookup helpers. No blockchain node
required — callbacks are stubbed with deterministic fake tx hashes.
"""

from __future__ import annotations

import time
from collections.abc import Callable

import pytest

from aitbc.crypto.payment_escrow import (
    EscrowEntry,
    EscrowStatus,
    PaymentEscrow,
)

REQUESTER = "0x" + "11" * 20
AGENT = "0x" + "22" * 20
CHAIN_ID = "ait-hub"


def _make_lock_callback(calls: list[tuple[str, str, str, int]]) -> Callable[[str, str, str, int], str]:
    def _cb(chain_id: str, from_addr: str, to_addr: str, amount: int) -> str:
        calls.append((chain_id, from_addr, to_addr, amount))
        return "lock-tx-" + str(len(calls))

    return _cb


def _make_release_callback(calls: list[tuple[str, str, str, int]]) -> Callable[[str, str, str, int], str]:
    def _cb(chain_id: str, from_addr: str, to_addr: str, amount: int) -> str:
        calls.append((chain_id, from_addr, to_addr, amount))
        return "release-tx-" + str(len(calls))

    return _cb


def _make_refund_callback(calls: list[tuple[str, str, str, int]]) -> Callable[[str, str, str, int], str]:
    def _cb(chain_id: str, from_addr: str, to_addr: str, amount: int) -> str:
        calls.append((chain_id, from_addr, to_addr, amount))
        return "refund-tx-" + str(len(calls))

    return _cb


# ---------------------------------------------------------------------------
# create_escrow
# ---------------------------------------------------------------------------


def test_create_escrow() -> None:
    escrow = PaymentEscrow()
    entry = escrow.create_escrow(
        task_id="task-1",
        chain_id=CHAIN_ID,
        requester=REQUESTER,
        agent=AGENT,
        amount=1000,
        fee=10,
    )
    assert entry.task_id == "task-1"
    assert entry.chain_id == CHAIN_ID
    assert entry.requester == REQUESTER
    assert entry.agent == AGENT
    assert entry.amount == 1000
    assert entry.fee == 10
    assert entry.status == EscrowStatus.PENDING
    assert entry.escrow_id  # uuid populated
    assert entry.expires_at is not None
    assert entry.created_at <= time.time()
    assert entry.locked_at is None
    assert entry.tx_hash_lock is None


def test_create_escrow_zero_amount_raises() -> None:
    escrow = PaymentEscrow()
    with pytest.raises(ValueError, match="must be positive"):
        escrow.create_escrow("task-1", CHAIN_ID, REQUESTER, AGENT, amount=0)
    with pytest.raises(ValueError, match="must be positive"):
        escrow.create_escrow("task-1", CHAIN_ID, REQUESTER, AGENT, amount=-5)


def test_default_timeout() -> None:
    escrow = PaymentEscrow(default_timeout=60.0)
    entry = escrow.create_escrow("task-1", CHAIN_ID, REQUESTER, AGENT, amount=100)
    assert entry.expires_at is not None
    # expires ~60s in the future, not the 3600 default
    assert 55 <= (entry.expires_at - time.time()) <= 65


def test_create_escrow_custom_timeout() -> None:
    escrow = PaymentEscrow(default_timeout=3600.0)
    entry = escrow.create_escrow("task-1", CHAIN_ID, REQUESTER, AGENT, amount=100, timeout=10.0)
    assert entry.expires_at is not None
    assert 5 <= (entry.expires_at - time.time()) <= 15


# ---------------------------------------------------------------------------
# lock
# ---------------------------------------------------------------------------


def test_lock_pending_escrow() -> None:
    escrow = PaymentEscrow()
    entry = escrow.create_escrow("task-1", CHAIN_ID, REQUESTER, AGENT, amount=100)
    locked = escrow.lock(entry.escrow_id)
    assert locked.status == EscrowStatus.LOCKED
    assert locked.locked_at is not None
    assert locked is entry  # same object, mutated in place


def test_lock_non_pending_raises() -> None:
    escrow = PaymentEscrow()
    entry = escrow.create_escrow("task-1", CHAIN_ID, REQUESTER, AGENT, amount=100)
    escrow.lock(entry.escrow_id)
    with pytest.raises(ValueError, match="not pending"):
        escrow.lock(entry.escrow_id)


def test_lock_unknown_raises() -> None:
    escrow = PaymentEscrow()
    with pytest.raises(ValueError, match="not found"):
        escrow.lock("does-not-exist")


def test_lock_callback_called() -> None:
    calls: list[tuple[str, str, str, int]] = []
    escrow = PaymentEscrow(lock_callback=_make_lock_callback(calls))
    entry = escrow.create_escrow("task-1", CHAIN_ID, REQUESTER, AGENT, amount=500)
    escrow.lock(entry.escrow_id)
    assert calls == [(CHAIN_ID, REQUESTER, AGENT, 500)]
    assert entry.tx_hash_lock == "lock-tx-1"


def test_no_callback_still_works() -> None:
    escrow = PaymentEscrow()  # no callbacks
    entry = escrow.create_escrow("task-1", CHAIN_ID, REQUESTER, AGENT, amount=100)
    escrow.lock(entry.escrow_id)
    assert entry.status == EscrowStatus.LOCKED
    assert entry.tx_hash_lock is None  # no callback → no tx hash
    escrow.release(entry.escrow_id)
    assert entry.status == EscrowStatus.RELEASED
    assert entry.tx_hash_release is None


# ---------------------------------------------------------------------------
# release
# ---------------------------------------------------------------------------


def test_release_locked_escrow() -> None:
    escrow = PaymentEscrow()
    entry = escrow.create_escrow("task-1", CHAIN_ID, REQUESTER, AGENT, amount=100)
    escrow.lock(entry.escrow_id)
    released = escrow.release(entry.escrow_id)
    assert released.status == EscrowStatus.RELEASED
    assert released.released_at is not None


def test_release_non_locked_raises() -> None:
    escrow = PaymentEscrow()
    entry = escrow.create_escrow("task-1", CHAIN_ID, REQUESTER, AGENT, amount=100)
    with pytest.raises(ValueError, match="not locked"):
        escrow.release(entry.escrow_id)


def test_release_callback_called() -> None:
    calls: list[tuple[str, str, str, int]] = []
    escrow = PaymentEscrow(release_callback=_make_release_callback(calls))
    entry = escrow.create_escrow("task-1", CHAIN_ID, REQUESTER, AGENT, amount=500)
    escrow.lock(entry.escrow_id)
    escrow.release(entry.escrow_id)
    # release sends from requester -> agent
    assert calls == [(CHAIN_ID, REQUESTER, AGENT, 500)]
    assert entry.tx_hash_release == "release-tx-1"


def test_release_clears_unpaid_work_review() -> None:
    """#3955: a landed release resolves the unpaid-work hold however it got
    here — the status API must not keep reporting unpaid_work_review on a
    released row. The flag value survives under *_resolved for audit."""
    escrow = PaymentEscrow()
    entry = escrow.create_escrow("task-1", CHAIN_ID, REQUESTER, AGENT, amount=100)
    escrow.lock(entry.escrow_id)
    entry.metadata["unpaid_work_review"] = "attested_below_agreed_price"
    entry.metadata["unpaid_work_flagged_at"] = time.time() - 60
    entry.metadata["attested_units"] = "7500"
    entry.metadata["attestation_job_tx_hash"] = "0xattest"
    released = escrow.release(entry.escrow_id)
    assert released.status == EscrowStatus.RELEASED
    assert "unpaid_work_review" not in released.metadata
    assert "unpaid_work_flagged_at" not in released.metadata
    assert released.metadata["unpaid_work_review_resolved"] == "attested_below_agreed_price"
    # evidence keys stay — they are the audit trail, not the hold
    assert released.metadata["attested_units"] == "7500"
    assert released.metadata["attestation_job_tx_hash"] == "0xattest"


def test_release_without_review_flag_adds_no_resolved_marker() -> None:
    escrow = PaymentEscrow()
    entry = escrow.create_escrow("task-1", CHAIN_ID, REQUESTER, AGENT, amount=100)
    escrow.lock(entry.escrow_id)
    released = escrow.release(entry.escrow_id)
    assert "unpaid_work_review_resolved" not in released.metadata


def test_release_clears_sweep_flag_values_too() -> None:
    """#3955: any unpaid_work_review value is an unresolved hold — release
    resolves attested_release_failing / probe flags the same way."""
    escrow = PaymentEscrow()
    entry = escrow.create_escrow("task-1", CHAIN_ID, REQUESTER, AGENT, amount=100)
    escrow.lock(entry.escrow_id)
    entry.metadata["unpaid_work_review"] = "attested_release_failing"
    released = escrow.release(entry.escrow_id)
    assert "unpaid_work_review" not in released.metadata
    assert released.metadata["unpaid_work_review_resolved"] == "attested_release_failing"


# ---------------------------------------------------------------------------
# refund
# ---------------------------------------------------------------------------


def test_refund_locked_escrow() -> None:
    escrow = PaymentEscrow()
    entry = escrow.create_escrow("task-1", CHAIN_ID, REQUESTER, AGENT, amount=100)
    escrow.lock(entry.escrow_id)
    refunded = escrow.refund(entry.escrow_id)
    assert refunded.status == EscrowStatus.REFUNDED


def test_refund_non_locked_raises() -> None:
    escrow = PaymentEscrow()
    entry = escrow.create_escrow("task-1", CHAIN_ID, REQUESTER, AGENT, amount=100)
    with pytest.raises(ValueError, match="not locked"):
        escrow.refund(entry.escrow_id)
    escrow.lock(entry.escrow_id)
    escrow.release(entry.escrow_id)
    with pytest.raises(ValueError, match="not locked"):
        escrow.refund(entry.escrow_id)


def test_refund_callback_called() -> None:
    calls: list[tuple[str, str, str, int]] = []
    escrow = PaymentEscrow(refund_callback=_make_refund_callback(calls))
    entry = escrow.create_escrow("task-1", CHAIN_ID, REQUESTER, AGENT, amount=500)
    escrow.lock(entry.escrow_id)
    escrow.refund(entry.escrow_id)
    # refund sends from agent -> requester (funds return to payer)
    assert calls == [(CHAIN_ID, AGENT, REQUESTER, 500)]
    assert entry.tx_hash_refund == "refund-tx-1"


# ---------------------------------------------------------------------------
# expire_stale
# ---------------------------------------------------------------------------


def test_expire_stale_refunds() -> None:
    refund_calls: list[tuple[str, str, str, int]] = []
    escrow = PaymentEscrow(refund_callback=_make_refund_callback(refund_calls))
    entry = escrow.create_escrow("task-1", CHAIN_ID, REQUESTER, AGENT, amount=100, timeout=3600.0)
    # #2866: non-positive timeouts are rejected — backdate expires_at instead.
    entry.expires_at = time.time() - 1
    escrow.lock(entry.escrow_id)
    expired = escrow.expire_stale()
    assert len(expired) == 1
    assert expired[0].status == EscrowStatus.REFUNDED
    assert refund_calls == [(CHAIN_ID, AGENT, REQUESTER, 100)]


def test_expire_stale_no_locked() -> None:
    escrow = PaymentEscrow()
    # Pending escrow, not locked → not expired
    escrow.create_escrow("task-1", CHAIN_ID, REQUESTER, AGENT, amount=100, timeout=3600.0)
    assert escrow.expire_stale() == []


def test_expire_stale_skips_non_expired() -> None:
    escrow = PaymentEscrow()
    entry = escrow.create_escrow("task-1", CHAIN_ID, REQUESTER, AGENT, amount=100, timeout=3600.0)
    escrow.lock(entry.escrow_id)
    assert escrow.expire_stale() == []
    assert entry.status == EscrowStatus.LOCKED


# ---------------------------------------------------------------------------
# lookup helpers
# ---------------------------------------------------------------------------


def test_get_escrow() -> None:
    escrow = PaymentEscrow()
    entry = escrow.create_escrow("task-1", CHAIN_ID, REQUESTER, AGENT, amount=100)
    assert escrow.get_escrow(entry.escrow_id) is entry
    assert escrow.get_escrow("missing") is None


def test_get_escrow_for_task() -> None:
    escrow = PaymentEscrow()
    entry = escrow.create_escrow("task-42", CHAIN_ID, REQUESTER, AGENT, amount=100)
    assert escrow.get_escrow_for_task("task-42") is entry
    assert escrow.get_escrow_for_task("missing") is None


def test_get_escrow_for_task_prefers_active_over_terminal() -> None:
    """A reused task_id must resolve to the live escrow, not the first row.

    Regression: a terminal (RELEASED) escrow for task-x used to shadow a
    later resubmission's active escrow — complete/fail then 409'd on the
    dead record while the funded one was unreachable by task_id.
    """
    escrow = PaymentEscrow()
    old = escrow.create_escrow("task-x", CHAIN_ID, REQUESTER, AGENT, amount=100)
    old.created_at = 1000.0
    escrow.lock(old.escrow_id)
    escrow.release(old.escrow_id)
    new = escrow.create_escrow("task-x", CHAIN_ID, REQUESTER, AGENT, amount=200)
    new.created_at = 2000.0
    escrow.lock(new.escrow_id)
    assert escrow.get_escrow_for_task("task-x") is new
    # Once the active escrow also goes terminal, the newest row wins.
    escrow.release(new.escrow_id)
    assert escrow.get_escrow_for_task("task-x") is new


def test_get_escrows_by_status() -> None:
    escrow = PaymentEscrow()
    e1 = escrow.create_escrow("t1", CHAIN_ID, REQUESTER, AGENT, amount=100)
    e2 = escrow.create_escrow("t2", CHAIN_ID, REQUESTER, AGENT, amount=200)
    escrow.lock(e2.escrow_id)
    pending = escrow.get_escrows_by_status(EscrowStatus.PENDING)
    locked = escrow.get_escrows_by_status(EscrowStatus.LOCKED)
    assert pending == [e1]
    assert locked == [e2]
    assert escrow.get_escrows_by_status(EscrowStatus.RELEASED) == []


def test_get_all_escrows() -> None:
    escrow = PaymentEscrow()
    e1 = escrow.create_escrow("t1", CHAIN_ID, REQUESTER, AGENT, amount=100)
    e2 = escrow.create_escrow("t2", CHAIN_ID, REQUESTER, AGENT, amount=200)
    all_entries = escrow.get_all_escrows()
    assert len(all_entries) == 2
    assert e1 in all_entries
    assert e2 in all_entries


# ---------------------------------------------------------------------------
# package re-export
# ---------------------------------------------------------------------------


def test_package_reexport() -> None:
    from aitbc.crypto import EscrowEntry as ExportedEntry, EscrowStatus as ExportedStatus, PaymentEscrow as ExportedEscrow

    assert ExportedEntry is EscrowEntry
    assert ExportedStatus is EscrowStatus
    assert ExportedEscrow is PaymentEscrow


# ---------------------------------------------------------------------------
# #1750: thread safety — the agent-coordinator now runs escrow transitions
# via asyncio.to_thread, so concurrent endpoint/sweeper threads must not
# corrupt the in-memory store or double-transition an entry.
# ---------------------------------------------------------------------------


def test_concurrent_transitions_from_threads() -> None:
    import threading

    lock_calls: list[tuple[str, str, str, int]] = []
    escrow = PaymentEscrow(lock_callback=_make_lock_callback(lock_calls))
    entries = [escrow.create_escrow(f"t{i}", CHAIN_ID, REQUESTER, AGENT, amount=100) for i in range(20)]

    errors: list[BaseException] = []

    def worker(entry: EscrowEntry) -> None:
        try:
            escrow.lock(entry.escrow_id)
        # collect for assertion
        except Exception as e:  # noqa: BLE001
            errors.append(e)

    threads = [threading.Thread(target=worker, args=(e,)) for e in entries]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert errors == []
    assert all(e.status == EscrowStatus.LOCKED for e in entries)
    # Exactly one lock callback per entry — no double submission.
    assert len(lock_calls) == 20


def test_concurrent_release_and_expire_stale() -> None:
    import threading
    import time as _time

    escrow = PaymentEscrow()
    entry = escrow.create_escrow("t-race", CHAIN_ID, REQUESTER, AGENT, amount=100, timeout=3600.0)
    # #2866: non-positive timeouts are rejected — backdate expires_at instead.
    entry.expires_at = _time.time() - 1
    escrow.lock(entry.escrow_id)

    release_calls: list[tuple[str, str, str, int]] = []
    refund_calls: list[tuple[str, str, str, int]] = []
    escrow._release_callback = _make_release_callback(release_calls)
    escrow._refund_callback = _make_refund_callback(refund_calls)

    errors: list[BaseException] = []

    def do_release() -> None:
        try:
            _time.sleep(0.01)
            escrow.release(entry.escrow_id)
        except ValueError:
            pass  # lost the race to refund — a valid terminal outcome
        except Exception as e:  # noqa: BLE001
            errors.append(e)

    def do_expire() -> None:
        try:
            _time.sleep(0.02)
            escrow.expire_stale()
        except Exception as e:  # noqa: BLE001
            errors.append(e)

    t1 = threading.Thread(target=do_release)
    t2 = threading.Thread(target=do_expire)
    t1.start()
    t2.start()
    t1.join()
    t2.join()

    assert errors == []
    # Exactly one terminal transition won; the loser saw a non-LOCKED status.
    assert entry.status in (EscrowStatus.RELEASED, EscrowStatus.REFUNDED)
    assert len(release_calls) + len(refund_calls) == 1


class TestTimeoutBounds:
    """#2866: create_escrow must reject non-finite/non-positive/huge timeouts —
    they land directly in expires_at (un-sweepable or instantly-refunding)."""

    @pytest.mark.parametrize("bad", [-1.0, 0.0, float("nan"), float("inf"), float("-inf"), 3_000_000.0])
    def test_invalid_timeout_rejected(self, bad):
        escrow = PaymentEscrow()
        with pytest.raises(ValueError, match="timeout"):
            escrow.create_escrow(
                task_id="t-bad-timeout",
                chain_id=CHAIN_ID,
                requester=REQUESTER,
                agent=AGENT,
                amount=100,
                timeout=bad,
            )

    @pytest.mark.parametrize("good", [1.0, 60.0, 3600.0, 2_592_000.0])
    def test_valid_timeout_accepted(self, good):
        escrow = PaymentEscrow()
        entry = escrow.create_escrow(
            task_id=f"t-ok-timeout-{good}",
            chain_id=CHAIN_ID,
            requester=REQUESTER,
            agent=AGENT,
            amount=100,
            timeout=good,
        )
        assert entry.expires_at is not None
        assert entry.expires_at > time.time()

    def test_default_timeout_still_applies(self):
        escrow = PaymentEscrow(default_timeout=60.0)
        entry = escrow.create_escrow(
            task_id="t-default-timeout",
            chain_id=CHAIN_ID,
            requester=REQUESTER,
            agent=AGENT,
            amount=100,
        )
        assert entry.expires_at is not None
        assert entry.expires_at <= time.time() + 61

    @pytest.mark.parametrize("bad_default", [-1.0, float("nan"), float("inf"), 3_000_000.0])
    def test_bad_default_timeout_rejected(self, bad_default):
        # timeout=None falls back to default_timeout — it must be validated too.
        escrow = PaymentEscrow(default_timeout=bad_default)
        with pytest.raises(ValueError, match="timeout"):
            escrow.create_escrow(
                task_id="t-bad-default",
                chain_id=CHAIN_ID,
                requester=REQUESTER,
                agent=AGENT,
                amount=100,
            )
