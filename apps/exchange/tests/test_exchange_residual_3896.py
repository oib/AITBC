"""#3896 pins — exchange residual bundle.

* ``sys.path.insert(0, _REPO_ROOT)`` on the two public oracle GET routes is
  guarded — repeated requests must not grow ``sys.path``.
* ``_rate_limit_hit`` hard-evicts oldest-inserted buckets when the expired
  sweep frees nothing under a fresh-key flood.
* ``_note_watchlist_logged`` bounds the watchlist dedup set.
* ``_match_candidates`` streams rows in batches on a dedicated read cursor
  instead of one ``fetchall()`` inside the write transaction.
"""

from __future__ import annotations

import inspect
import sqlite3
import sys
from decimal import Decimal
from unittest.mock import MagicMock, patch

import pytest


@pytest.fixture
def temp_db(tmp_path):
    """Temporary exchange DB built from the real schema constants."""
    from apps.exchange.simple_exchange import db as exchange_db

    db_path = str(tmp_path / "exchange.db")
    conn = sqlite3.connect(db_path)
    for stmt in (
        exchange_db._TRADES_SCHEMA,
        exchange_db._ORDERS_SCHEMA,
        exchange_db._NODE_REGISTRY_SCHEMA,
        exchange_db._ORDER_NONCES_SCHEMA,
        exchange_db._MARKET_OFFERS_SCHEMA,
        exchange_db._MARKET_ORDERS_SCHEMA,
    ):
        conn.execute(stmt)
    conn.commit()
    conn.close()
    return db_path


def _insert_order(db_path, order_type, amount, price, *, status="open", user="0xuser"):
    from apps.exchange.simple_exchange.db import to_ticks

    amount_d, price_d = Decimal(amount), Decimal(price)
    conn = sqlite3.connect(db_path)
    cur = conn.execute(
        "INSERT INTO orders (order_type, amount, price, total, filled, remaining, status, user_address,"
        " amount_ticks, price_ticks, filled_ticks, remaining_ticks)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            order_type,
            str(amount_d),
            str(price_d),
            str(amount_d * price_d),
            "0",
            str(amount_d),
            status,
            user,
            to_ticks(amount_d),
            to_ticks(price_d),
            to_ticks(Decimal("0")),
            to_ticks(amount_d),
        ),
    )
    conn.commit()
    conn.close()
    return cur.lastrowid


def _new_order(order_type, amount, price):
    return {
        "order_type": order_type,
        "amount": amount,
        "price": price,
        "total": str(Decimal(amount) * Decimal(price)),
        "filled": "0",
        "remaining": amount,
        "status": "open",
    }


def _run_match(db_path, order):
    from apps.exchange.simple_exchange.handlers.exchange import ExchangeMixin

    handler = MagicMock(spec=ExchangeMixin)
    handler._match_orders_in_txn = ExchangeMixin._match_orders_in_txn.__get__(handler, ExchangeMixin)
    conn = sqlite3.connect(db_path, timeout=30)
    conn.execute("BEGIN IMMEDIATE")
    cursor = conn.cursor()
    handler._match_orders_in_txn(cursor, order)
    conn.commit()
    conn.close()


class TestSysPathGuard:
    """The oracle GET routes must not append duplicate sys.path entries."""

    def _handler(self):
        from apps.exchange.simple_exchange.handlers.exchange import ExchangeMixin

        handler = MagicMock(spec=ExchangeMixin)
        handler.send_json_response = MagicMock()
        handler.send_error = MagicMock()
        handler.handle_exchange_history = ExchangeMixin.handle_exchange_history.__get__(handler, ExchangeMixin)
        handler.handle_exchange_price_json = ExchangeMixin.handle_exchange_price_json.__get__(handler, ExchangeMixin)
        return handler

    @pytest.mark.parametrize("method,args", [("handle_exchange_history", (None,)), ("handle_exchange_price_json", ())])
    def test_repeated_calls_add_one_path_entry(self, method, args, monkeypatch):
        from apps.exchange.simple_exchange.handlers import exchange_queries

        handler = self._handler()
        before = list(sys.path)
        with patch("aitbc.oracles.price_oracle.get_price_oracle") as mock_oracle:
            mock_oracle.return_value.get_price.return_value = None
            for _ in range(3):
                getattr(handler, method)(*args)
        additions = [p for p in sys.path if p not in before]
        assert additions.count(exchange_queries._REPO_ROOT) <= 1
        assert sys.path.count(exchange_queries._REPO_ROOT) == before.count(exchange_queries._REPO_ROOT) + (
            1 if exchange_queries._REPO_ROOT not in before else 0
        )


class TestRateBucketHardEvict:
    def test_fresh_key_flood_stays_capped(self, monkeypatch):
        from apps.exchange.simple_exchange.handlers import base

        monkeypatch.setattr(base, "_RATE_MAX_KEYS", 5)
        base._RATE_BUCKETS.clear()
        try:
            # Five fresh buckets — the expired sweep frees nothing.
            for i in range(5):
                assert base._rate_limit_hit(f"k{i}", 100) is False
            # Sixth distinct key must evict the oldest-inserted bucket.
            assert base._rate_limit_hit("k5", 100) is False
            assert len(base._RATE_BUCKETS) <= 5
            assert "k0" not in base._RATE_BUCKETS
            assert "k5" in base._RATE_BUCKETS
        finally:
            base._RATE_BUCKETS.clear()


class TestWatchlistLoggedBound:
    def test_cap_clears_and_stays_bounded(self, monkeypatch):
        from apps.exchange.simple_exchange.handlers import exchange_helpers as helpers

        monkeypatch.setattr(helpers, "_WATCHLIST_LOGGED_MAX", 3)
        helpers._WATCHLIST_LOGGED.clear()
        try:
            for addr in ("0xa", "0xb", "0xc"):
                helpers._note_watchlist_logged(addr)
            assert len(helpers._WATCHLIST_LOGGED) == 3
            helpers._note_watchlist_logged("0xd")
            # Overflow cleared the set, then recorded the new address.
            assert helpers._WATCHLIST_LOGGED == {"0xd"}
        finally:
            helpers._WATCHLIST_LOGGED.clear()


class TestMatchCandidatesStreaming:
    def test_returns_lazy_batch_iterator(self, temp_db):
        from apps.exchange.simple_exchange.handlers.exchange_matching import _match_candidates

        _insert_order(temp_db, "SELL", "1", "2")
        conn = sqlite3.connect(temp_db)
        conn.execute("BEGIN IMMEDIATE")
        cursor = conn.cursor()
        rows = _match_candidates(cursor, "BUY", 2 * 10**8, "", None, "", "", "")
        assert inspect.isgenerator(rows)
        # Nothing fetched until iterated — the SELECT has not run yet.
        conn.rollback()
        conn.close()

    def test_multi_batch_matching_preserves_order(self, temp_db):
        from apps.exchange.simple_exchange.handlers import exchange_matching

        # 300 compatible sells (> _MATCH_BATCH) at descending prices; the
        # buy fills only part of the book — every batch boundary is crossed
        # only if more than one chunk is needed.
        n = exchange_matching._MATCH_BATCH + 44
        for i in range(n):
            _insert_order(temp_db, "SELL", "1", str(1000 - i))
        _run_match(temp_db, _new_order("BUY", str(exchange_matching._MATCH_BATCH + 10), "1000"))
        conn = sqlite3.connect(temp_db)
        trades = conn.execute("SELECT COUNT(*) FROM trades").fetchone()[0]
        filled = conn.execute("SELECT COUNT(*) FROM orders WHERE order_type = 'SELL' AND status != 'open'").fetchone()[0]
        conn.close()
        assert trades == exchange_matching._MATCH_BATCH + 10
        assert filled == exchange_matching._MATCH_BATCH + 10

    def test_early_fill_does_not_require_full_scan(self, temp_db):
        from apps.exchange.simple_exchange.handlers import exchange_matching

        n = exchange_matching._MATCH_BATCH * 2
        for i in range(n):
            _insert_order(temp_db, "SELL", "1", str(1000 - i))
        # Buy fills from the first candidate only — the remaining ~511 rows
        # must never be needed for correctness.
        _run_match(temp_db, _new_order("BUY", "1", "1000"))
        conn = sqlite3.connect(temp_db)
        trades = conn.execute("SELECT COUNT(*) FROM trades").fetchone()[0]
        conn.close()
        assert trades == 1
