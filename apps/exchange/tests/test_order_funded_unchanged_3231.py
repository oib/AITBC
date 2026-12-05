"""Pins for AUDIT-EXCHANGE-ORDER-FUNDED-200-UNCHANGED-STRANDS-ESCROW-1 (#3231).

``_order_funded_apply`` answered 200 "unchanged" for ANY order that was no
longer open+unfunded — including cancelled, expired, or funded-by-another-
lock rows — without comparing the posted ``backing_tx_hash`` to the stored
one. The wallet settlement monitor reads that 200 as "funded" and marks the
escrow lock terminal, so a user cancel landing between the monitor's order
read and its post stranded the AIT in escrow with no refund row and no
alert.

Pins:

- cancelled order + order_funded → **409** (monitor takes its refund path),
- expired-window order → **409**,
- order already funded by a DIFFERENT lock → **409**,
- true idempotent retry — stored backing_tx_hash == posted hash → **200
  unchanged** (also covers open+funded same-hash reposts).
"""

import importlib.util
import sqlite3
from decimal import Decimal
from pathlib import Path

from eth_account import Account

# Sibling harness by file path — same reason as test_internal_validation_3048.
_spec = importlib.util.spec_from_file_location(
    "_internal_settlement_harness_3231",
    Path(__file__).with_name("test_internal_settlement.py"),
)
_harness = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_harness)
# autouse fixture

_env = _harness._env  # noqa: F401
# fixture
exchange_db = _harness.exchange_db  # noqa: F401
# fixture
settlement_on = _harness.settlement_on  # noqa: F401
_handler = _harness._handler
_last_json = _harness._last_json
_order_body = _harness._order_body
_place = _harness._place
_post = _harness._post
_register = _harness._register
_row = _harness._row
_set_payout = _harness._set_payout
_txh = _harness._txh

_LOCK = int(Decimal("10.1") * 100_000_000)  # remaining 10 AIT + fee headroom


def _sell_order(db_path, h, *, label="n-fund"):
    """Registered seller + unfunded SELL; returns (account, order doc)."""
    seller, payout = Account.create(), Account.create()
    _register(db_path, seller.address, seller.key.hex(), label)
    _set_payout(db_path, h, seller.address, seller.key.hex(), payout.address, nonce=1)
    _place(db_path, h, _order_body(seller.address, seller.key.hex(), side="SELL", amount=10, price="0.001", nonce=2))
    return seller, _last_json(h)


def _funded_event(order_id, backing_n):
    return {
        "event": "order_funded",
        "order_id": order_id,
        "locked_ticks": _LOCK,
        "backing_tx_hash": _txh(backing_n),
        "head": 1000,
    }


def _set_status(db_path, order_id, status):
    conn = sqlite3.connect(db_path)
    conn.execute("UPDATE orders SET status = ? WHERE id = ?", (status, order_id))
    conn.commit()
    conn.close()


def test_cancelled_order_funded_is_409(exchange_db, settlement_on):
    h = _handler()
    _seller, doc = _sell_order(exchange_db, h)
    _set_status(exchange_db, doc["id"], "cancelled")
    _post(h, exchange_db, _funded_event(doc["id"], 301))
    assert h.send_json_response.call_args[1].get("status") == 409
    assert "not fundable" in h.send_json_response.call_args[0][0]["error"]
    # The order must NOT be marked funded — the lock goes to refund.
    row = _row(exchange_db, "SELECT status, funded_state, backing_tx_hash FROM orders WHERE id = ?", (doc["id"],))
    assert row == ("cancelled", "unfunded", None)


def test_expired_window_order_funded_is_409(exchange_db, settlement_on):
    h = _handler()
    _seller, doc = _sell_order(exchange_db, h)
    # Flip expiry_height below the event head — order is open+unfunded but
    # its backing window already closed (lazy-expiry equivalent).
    conn = sqlite3.connect(exchange_db)
    conn.execute("UPDATE orders SET expiry_height = 500 WHERE id = ?", (doc["id"],))
    conn.commit()
    conn.close()
    _post(h, exchange_db, _funded_event(doc["id"], 302))
    # The pre-existing expiry check (row[7] <= head) still fires first —
    # either way it must be a refusal, never a 200.
    assert h.send_json_response.call_args[1].get("status") == 409


def test_funded_by_another_lock_is_409(exchange_db, settlement_on):
    h = _handler()
    _seller, doc = _sell_order(exchange_db, h)
    # First lock funds the order.
    _post(h, exchange_db, _funded_event(doc["id"], 303))
    assert _last_json(h)["funded_state"] == "funded"
    # A second, different lock arrives (double-submit / monitor retry race).
    _post(h, exchange_db, _funded_event(doc["id"], 304))
    assert h.send_json_response.call_args[1].get("status") == 409
    # Stored backing stays the first lock.
    row = _row(exchange_db, "SELECT backing_tx_hash FROM orders WHERE id = ?", (doc["id"],))
    assert row[0] == _txh(303)


def test_same_hash_repost_is_200_unchanged(exchange_db, settlement_on):
    """True idempotent retry: order funded by THIS lock, repost same hash."""
    h = _handler()
    _seller, doc = _sell_order(exchange_db, h)
    _post(h, exchange_db, _funded_event(doc["id"], 305))
    assert _last_json(h)["funded_state"] == "funded"
    _post(h, exchange_db, _funded_event(doc["id"], 305))
    resp = _last_json(h)
    assert resp.get("unchanged") is True
    assert h.send_json_response.call_args[1].get("status", 200) == 200


def test_cancelled_but_same_hash_still_200(exchange_db, settlement_on):
    """Edge: funded order later cancelled, monitor reposts the SAME lock —
    the hash proves it is the same deposit, so unchanged (not a new lock
    needing refund)."""
    h = _handler()
    _seller, doc = _sell_order(exchange_db, h)
    _post(h, exchange_db, _funded_event(doc["id"], 306))
    assert _last_json(h)["funded_state"] == "funded"
    _set_status(exchange_db, doc["id"], "cancelled")
    _post(h, exchange_db, _funded_event(doc["id"], 306))
    resp = _last_json(h)
    assert resp.get("unchanged") is True
