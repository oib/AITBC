"""#4497 pin: monitor-state setters must be write-conditional.

The bridge monitor family persists scan cursors and high-water marks every
poll cycle — several times per minute in steady state, indefinitely. Before
the fix, every one of those writes was an unconditional INSERT OR REPLACE:
sqlite has no write avoidance, so an unchanged value still dirtied the page,
grew the WAL, and forced checkpoint churn. On hub that family of no-op
writes measured ~30MB/10min of pure write amplification against a fully
static database.

The pin records the SQL each setter actually issues (sqlite trace callback
on the real connection): an unchanged rewrite must issue NO write statement
at all, while value changes and real clears must still land exactly once.
"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest

from wallet_app.bridge.bridge_db import init_db
from wallet_app.bridge import bridge_db_deposits


@pytest.fixture
def traced_db(tmp_path: Path):
    """Fresh bridge DB with every setter connection traced for write SQL."""
    db_path = tmp_path / "bridge.db"
    statements: list[str] = []
    real_connect = bridge_db_deposits._connect_db

    def tracing_connect(*args, **kwargs):
        conn = real_connect(*args, **kwargs)
        conn.set_trace_callback(statements.append)
        return conn

    with patch("wallet_app.bridge.bridge_db.DB_PATH", str(db_path)):
        init_db()
        with patch.object(bridge_db_deposits, "_connect_db", tracing_connect):
            yield str(db_path), statements


def _write_statements(statements: list[str]) -> list[str]:
    return [s for s in statements if s.lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE", "REPLACE"))]


class TestSetMonitorStateWriteConditional:
    def test_identical_rewrite_issues_no_write_sql(self, traced_db):
        _, statements = traced_db
        bridge_db_deposits.set_monitor_state("k", "v1")
        first_pass = len(_write_statements(statements))
        assert first_pass == 1, "the initial write must land"
        statements.clear()
        for _ in range(5):
            bridge_db_deposits.set_monitor_state("k", "v1")
        assert _write_statements(statements) == [], "unchanged rewrite must issue no write SQL"

    def test_changed_value_still_persists_once(self, traced_db):
        _, statements = traced_db
        bridge_db_deposits.set_monitor_state("k", "v1")
        statements.clear()
        bridge_db_deposits.set_monitor_state("k", "v2")
        assert len(_write_statements(statements)) == 1
        assert bridge_db_deposits.get_monitor_state("k") == "v2"

    def test_delete_absent_key_issues_no_write_sql(self, traced_db):
        _, statements = traced_db
        statements.clear()
        for _ in range(3):
            bridge_db_deposits.set_monitor_state("never-existed", None)
        assert _write_statements(statements) == [], "deleting an absent key must not write"

    def test_delete_present_key_still_clears(self, traced_db):
        _, statements = traced_db
        bridge_db_deposits.set_monitor_state("k", "v1")
        statements.clear()
        bridge_db_deposits.set_monitor_state("k", None)
        assert len(_write_statements(statements)) == 1
        assert bridge_db_deposits.get_monitor_state("k") is None


class TestDepositScanCursorWriteConditional:
    def test_unchanged_cursor_rewrite_issues_no_write_sql(self, traced_db):
        _, statements = traced_db
        bridge_db_deposits.set_deposit_scan_cursor(1000)
        statements.clear()
        for _ in range(5):
            bridge_db_deposits.set_deposit_scan_cursor(1000)
        assert _write_statements(statements) == [], "unchanged cursor rewrite must issue no write SQL"

    def test_advanced_cursor_still_persists(self, traced_db):
        _, statements = traced_db
        bridge_db_deposits.set_deposit_scan_cursor(1000)
        statements.clear()
        bridge_db_deposits.set_deposit_scan_cursor(1001)
        assert len(_write_statements(statements)) == 1
        assert bridge_db_deposits.get_deposit_scan_cursor() == 1001

    def test_reclearing_issues_no_write_sql(self, traced_db):
        _, statements = traced_db
        bridge_db_deposits.set_deposit_scan_cursor(1000)
        bridge_db_deposits.set_deposit_scan_cursor(None)
        statements.clear()
        bridge_db_deposits.set_deposit_scan_cursor(None)
        assert _write_statements(statements) == [], "re-clearing an absent cursor must not write"
