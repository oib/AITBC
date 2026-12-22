"""MEM-EXCHANGE-RETENTION-1 (#3895): indexes + terminal-row retention.

Pins the two halves of the row:

- init_db creates the indexes the hot paths need (book matching
  status+type+price_ticks, per-user user_address, trades created_at);
- purge_terminal_records deletes only old terminal rows — open orders,
  recent terminals, and in-flight settlement trades all survive — in
  bounded batches, and retention_settings reads the env knobs.
"""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from apps.exchange.simple_exchange import db as exchange_db


def _ts(days_ago: float) -> str:
    return (datetime.now(UTC) - timedelta(days=days_ago)).strftime("%Y-%m-%d %H:%M:%S")


@pytest.fixture()
def exchange_file_db(tmp_path: Path, monkeypatch):
    """Full init_db schema on a temp file; yields (db_path, conn)."""
    db_path = tmp_path / "exchange.db"
    monkeypatch.setenv("EXCHANGE_DATABASE_URL", f"sqlite:///{db_path}")
    exchange_db.init_db()
    conn = sqlite3.connect(db_path)
    yield db_path, conn
    conn.close()


def _insert_order(conn, *, status: str, created_at: str, user: str = "0xU") -> int:
    cur = conn.execute(
        "INSERT INTO orders (order_type, amount, price, total, remaining, status, created_at, user_address)"
        " VALUES ('BUY', '1', '1', '1', '1', ?, ?, ?)",
        (status, created_at, user),
    )
    conn.commit()
    return cur.lastrowid


def _insert_trade(conn, *, created_at: str, settlement_state: str | None) -> int:
    cur = conn.execute(
        "INSERT INTO trades (amount, price, total, created_at, settlement_state) VALUES ('1','1','1',?,?)",
        (created_at, settlement_state),
    )
    conn.commit()
    return cur.lastrowid


class TestIndexes:
    def test_purge_predicates_match_status_constants(self) -> None:
        """#5015: the purge predicates are static literals (interpolating
        the tuples into the same string as the orphan-check SELECT trips
        bandit B608, and a dead nosec fails the gate). They must never
        drift from the status constants they mirror."""
        import inspect

        import apps.exchange.simple_exchange.db as db_mod

        fn_src = inspect.getsource(db_mod.purge_terminal_records)
        for status in db_mod._TERMINAL_ORDER_STATUSES:
            assert f"'{status}'" in fn_src
        for state in db_mod._SETTLED_TRADE_STATES:
            assert f"'{state}'" in fn_src

    def test_hot_path_indexes_exist(self, exchange_file_db) -> None:
        _db_path, conn = exchange_file_db
        names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='index'")}
        assert "idx_orders_status_type_price" in names
        assert "idx_orders_user_address" in names
        assert "idx_trades_created_at" in names
        # Book query shape: equality on status+type, range+order on price_ticks.
        plan = " ".join(
            r[-1]
            for r in conn.execute(
                "EXPLAIN QUERY PLAN SELECT id FROM orders WHERE status='open' AND order_type='SELL'"
                " AND price_ticks <= 5 ORDER BY price_ticks ASC LIMIT 20"
            )
        )
        assert "idx_orders_status_type_price" in plan


class TestPurge:
    def test_terminal_rows_purged_recent_and_inflight_kept(self, exchange_file_db) -> None:
        _db_path, conn = exchange_file_db
        old_open = _insert_order(conn, status="open", created_at=_ts(100))
        _insert_order(conn, status="filled", created_at=_ts(100))
        _insert_order(conn, status="cancelled", created_at=_ts(100))
        _insert_order(conn, status="expired", created_at=_ts(100))
        recent_filled = _insert_order(conn, status="filled", created_at=_ts(1))

        _insert_trade(conn, created_at=_ts(200), settlement_state="settled")
        _insert_trade(conn, created_at=_ts(200), settlement_state=None)
        old_inflight = _insert_trade(conn, created_at=_ts(200), settlement_state="locked")
        recent_trade = _insert_trade(conn, created_at=_ts(1), settlement_state="settled")

        deleted = exchange_db.purge_terminal_records(order_retention_days=30, trade_retention_days=90)
        assert deleted == {"orders": 3, "trades": 2}

        remaining_orders = {r[0] for r in conn.execute("SELECT id FROM orders")}
        assert remaining_orders == {old_open, recent_filled}
        remaining_trades = {r[0] for r in conn.execute("SELECT id FROM trades")}
        assert remaining_trades == {old_inflight, recent_trade}

    def test_batching_bounds_each_sweep(self, exchange_file_db) -> None:
        _db_path, conn = exchange_file_db
        for _ in range(5):
            _insert_order(conn, status="cancelled", created_at=_ts(60))
        deleted = exchange_db.purge_terminal_records(
            order_retention_days=30, trade_retention_days=90, batch_size=2, max_batches=2
        )
        assert deleted["orders"] == 4  # 2 batches x 2 — one row survives this sweep
        assert conn.execute("SELECT COUNT(*) FROM orders").fetchone()[0] == 1
        # A second sweep finishes the backlog.
        deleted = exchange_db.purge_terminal_records(order_retention_days=30, trade_retention_days=90, batch_size=2)
        assert deleted["orders"] == 1
        assert conn.execute("SELECT COUNT(*) FROM orders").fetchone()[0] == 0

    def test_open_orders_never_purged_regardless_of_age(self, exchange_file_db) -> None:
        _db_path, conn = exchange_file_db
        _insert_order(conn, status="open", created_at=_ts(3650))
        deleted = exchange_db.purge_terminal_records(order_retention_days=1, trade_retention_days=1)
        assert deleted["orders"] == 0
        assert conn.execute("SELECT COUNT(*) FROM orders").fetchone()[0] == 1


class TestRetentionSettings:
    def test_env_knobs(self, monkeypatch) -> None:
        monkeypatch.setenv("EXCHANGE_ORDER_RETENTION_DAYS", "45")
        monkeypatch.setenv("EXCHANGE_TRADE_RETENTION_DAYS", "120")
        monkeypatch.setenv("EXCHANGE_RETENTION_INTERVAL_SECONDS", "600")
        monkeypatch.setenv("EXCHANGE_RETENTION_BATCH", "500")
        assert exchange_db.retention_settings() == (45, 120, 600, 500)

    def test_defaults_and_bad_values(self, monkeypatch) -> None:
        for var in (
            "EXCHANGE_ORDER_RETENTION_DAYS",
            "EXCHANGE_TRADE_RETENTION_DAYS",
            "EXCHANGE_RETENTION_INTERVAL_SECONDS",
            "EXCHANGE_RETENTION_BATCH",
        ):
            monkeypatch.delenv(var, raising=False)
        assert exchange_db.retention_settings() == (30, 90, 3600, 1000)
        monkeypatch.setenv("EXCHANGE_ORDER_RETENTION_DAYS", "not-a-number")
        monkeypatch.setenv("EXCHANGE_RETENTION_BATCH", "-5")
        assert exchange_db.retention_settings()[:1] == (30,)
        assert exchange_db.retention_settings()[3] == 1000
