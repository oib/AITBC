"""Pins for AUDIT-EXCHANGE-WATCHLIST-RATIO-DIVIDES-CANCELS-BY-UNRELATED-PLACEMENTS-1 (#3236).

The cancel-ratio watchlist counted the numerator by ``cancelled_at`` inside
the window while the denominator counted placements by ``created_at`` —
two different populations. Bulk-cancelling week-old orders while holding a
few fresh live orders produced ratio > 1 and a public "watchlisted" flag on
a node whose current orders were never cancelled.

Pins:

- orders placed BEFORE the window and cancelled inside it do NOT count in
  the numerator (the audit repro: 10 fresh open + 19 old cancelled → not
  flagged),
- orders placed inside the window and cancelled (whenever) DO count —
  the flag still engages for a real cancel-everything pattern,
- ratio can never exceed 1 since numerator ⊆ denominator.
"""

import sqlite3
from datetime import UTC, datetime, timedelta

from apps.exchange.simple_exchange.handlers.exchange import ExchangeMixin

OLD = "0x" + "aa" * 20
MIXED = "0x" + "bb" * 20
CANCELER = "0x" + "cc" * 20


def _insert(conn, address, created_at, cancelled_at=None, status="open"):
    conn.execute(
        "INSERT INTO orders (order_type, amount, price, total, remaining, status, created_at, cancelled_at, user_address) "
        "VALUES ('SELL', '1', '0.001', '0.001', '1', ?, ?, ?, ?)",
        (status, created_at, cancelled_at, address),
    )


def _ts(dt):
    return dt.strftime("%Y-%m-%d %H:%M:%S")


def _flagged(exchange_db):
    conn = sqlite3.connect(exchange_db)
    try:
        return ExchangeMixin._watchlisted_addresses(conn.cursor())
    finally:
        conn.close()


def test_old_placements_cancelled_now_do_not_flag(exchange_db):
    """The audit repro: 10 fresh open orders + 19 old orders cancelled now.
    Old code: 19/10 = 1.9 → flagged. New: numerator counts only cancells of
    in-window placements → 0/10 → clean."""
    now = datetime.now(UTC)
    old_created = _ts(now - timedelta(days=3))
    conn = sqlite3.connect(exchange_db)
    try:
        for _ in range(10):
            _insert(conn, MIXED, _ts(now))
        for _ in range(19):
            _insert(conn, MIXED, old_created, cancelled_at=now.isoformat(), status="cancelled")
        conn.commit()
    finally:
        conn.close()
    flagged = _flagged(exchange_db)
    assert MIXED not in flagged
    assert OLD not in flagged


def test_in_window_cancels_still_flag(exchange_db):
    """Positive control: 10 orders placed AND cancelled inside the window —
    a genuine cancel-everything pattern still flags."""
    now = datetime.now(UTC)
    conn = sqlite3.connect(exchange_db)
    try:
        for _ in range(10):
            _insert(conn, CANCELER, _ts(now), cancelled_at=now.isoformat(), status="cancelled")
        conn.commit()
    finally:
        conn.close()
    assert CANCELER in _flagged(exchange_db)


def test_cancel_after_window_still_counts(exchange_db):
    """An order placed inside the window and cancelled AFTER the window
    still counts — numerator is 'placed in window AND cancelled', not
    'cancelled inside window'."""
    now = datetime.now(UTC)
    conn = sqlite3.connect(exchange_db)
    try:
        # Window is 24h; place 10 orders 1h ago, "cancel" them with a
        # cancelled_at far in the future is unrealistic — instead verify
        # the SQL population directly: created in window + cancelled_at set.
        for _ in range(10):
            _insert(
                conn,
                OLD,
                _ts(now - timedelta(hours=1)),
                cancelled_at=(now + timedelta(hours=1)).isoformat(),
                status="cancelled",
            )
        conn.commit()
    finally:
        conn.close()
    assert OLD in _flagged(exchange_db)
