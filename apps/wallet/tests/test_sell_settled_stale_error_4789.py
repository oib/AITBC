"""#4789 WALLET-SELL-SETTLED-STALE-ERROR-1 pins — a settled sell lock must
not keep the fee-float park error.

A sell lock parked ``queued_fee_settle`` carries
``error="sell_settle; escrow fee float deficit …"``. When the float top-up
lands and ``_resolve_escrow_sweep`` writes ``settled``, the COALESCE kept
that stale reason — ``wallet bridge sell status`` showed ``status:
settled`` next to ``error: fee_float``, which reads as a failure to anything
keying on ``error``.

The exchange lane solved the same class in #3380: a clean terminal state
('settled'/'refunded') carries no error unless the caller writes one
explicitly (operator audit notes). The sell lane's ``update_sell_lock_status``
now applies the same rule at the DB choke point.
"""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path

import pytest


@pytest.fixture
def bridge_db(tmp_path: Path, monkeypatch):
    """A fresh bridge DB in a temporary directory."""
    from wallet_app.bridge import bridge_db as db

    db_path = tmp_path / "bridge.db"
    monkeypatch.setattr(db, "DB_PATH", str(db_path))
    db.init_db()
    return db


def _lock(bridge_db, tx: str, status: str, error: str | None = None) -> None:
    bridge_db.insert_sell_lock(
        ait_tx_hash=tx,
        shop_ait_address="0x" + "a" * 40,
        amount_ait=Decimal("5"),
        status=status,
        error=error,
    )


def _row(bridge_db, tx: str) -> dict:
    row = bridge_db.get_sell_lock_by_ait_tx_hash(tx)
    assert row is not None
    return row


_FEE_FLOAT_ERROR = "sell_settle; escrow fee float deficit 0.5 AIT (need 5.1 AIT, have 4.6 AIT)"


def test_settled_clears_the_fee_float_park_error(bridge_db):
    """The reported bug: parked → settling → settled must not keep error."""
    _lock(bridge_db, "0xs4789", "queued_fee_settle", error=_FEE_FLOAT_ERROR)
    # Float top-up lands: the sweep signs and persists the in-flight intent.
    assert bridge_db.update_sell_lock_status("0xs4789", "settling", escrow_out_nonce=7) is True
    assert _row(bridge_db, "0xs4789")["error"] == _FEE_FLOAT_ERROR  # in-flight keeps it
    # Outflow seals: terminal write carries no error → stale park reason gone.
    assert (
        bridge_db.update_sell_lock_status("0xs4789", "settled", settle_tx_hash="0xseal", expected_statuses={"settling"})
        is True
    )
    row = _row(bridge_db, "0xs4789")
    assert row["status"] == "settled"
    assert row["settle_tx_hash"] == "0xseal"
    assert row["error"] is None


def test_refunded_clears_too(bridge_db):
    """Parity with #3380: 'refunded' is the other clean terminal state — a
    queued_fee_refund park reason is just as stale once the refund seals."""
    _lock(bridge_db, "0xr4789", "queued_fee_refund", error=_FEE_FLOAT_ERROR)
    assert bridge_db.update_sell_lock_status("0xr4789", "refunding", escrow_out_nonce=3) is True
    assert bridge_db.update_sell_lock_status("0xr4789", "refunded", refund_tx_hash="0xseal") is True
    assert _row(bridge_db, "0xr4789")["error"] is None


def test_explicit_error_on_terminal_write_is_preserved(bridge_db):
    """Operator confirm-swept writes ``error='operator:confirm-swept …'`` as
    an audit note — an explicit error still lands on a terminal write."""
    _lock(bridge_db, "0xop4789", "settling", error=_FEE_FLOAT_ERROR)
    assert (
        bridge_db.update_sell_lock_status(
            "0xop4789", "settled", error="operator:confirm-swept nonce verified", settle_tx_hash="0xseal"
        )
        is True
    )
    assert _row(bridge_db, "0xop4789")["error"] == "operator:confirm-swept nonce verified"


def test_non_terminal_status_keeps_error(bridge_db):
    """COALESCE semantics are unchanged off the terminal states: a
    needs_review_sweep verdict must survive later non-terminal touches."""
    _lock(bridge_db, "0xn4789", "settling", error="nonce consumed by unmatched tx")
    assert bridge_db.update_sell_lock_status("0xn4789", "needs_review_sweep") is True
    assert _row(bridge_db, "0xn4789")["error"] == "nonce consumed by unmatched tx"


def test_failed_keeps_its_reason(bridge_db):
    """'failed' is terminal but NOT clean — its error is the reason and must
    survive (same carve-out as #3380)."""
    _lock(bridge_db, "0xf4789", "settling", error="broadcast rejected")
    assert bridge_db.update_sell_lock_status("0xf4789", "failed", error="broadcast rejected") is True
    assert _row(bridge_db, "0xf4789")["error"] == "broadcast rejected"


def test_clear_error_flag_still_works(bridge_db):
    """The explicit escape hatch is unchanged — and now also covers a
    non-terminal caller that wants the column nulled."""
    _lock(bridge_db, "0xc4789", "settling", error="stale note")
    assert bridge_db.update_sell_lock_status("0xc4789", "settling", clear_error=True) is True
    assert _row(bridge_db, "0xc4789")["error"] is None
