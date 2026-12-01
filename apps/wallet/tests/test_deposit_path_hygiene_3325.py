"""#3325 pins — deposit-path dead code removal.

Covers: unused key/config globals removed from bridge_monitor, the
nonexistent "re-pick" loop comments corrected, generate_eth_address.py
deleted, and try/finally connection hygiene across bridge_db_deposits.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

_DEAD_GLOBALS = [
    "ETH_WALLET_PRIVATE_KEY",
    "BRIDGE_ADMIN_PRIVATE_KEY",
    "WITHDRAW_ENABLED",
    "WITHDRAW_POLL_INTERVAL",
    "MIN_AIT_WITHDRAW",
    "ETH_WITHDRAW_MIN_RESERVE",
]


@pytest.mark.parametrize("name", _DEAD_GLOBALS)
def test_dead_globals_removed(name: str):
    from wallet_app.bridge import bridge_monitor as bm

    assert not hasattr(bm, name), f"{name} is unused dead config — must stay removed"


def test_live_globals_kept():
    from wallet_app.bridge import bridge_monitor as bm

    for name in ("ETH_WALLET_ADDRESS", "GENESIS_WALLET_PRIVATE_KEY"):
        assert hasattr(bm, name), f"{name} is live — must not be removed"
    # DEFAULT_RECIPIENT was deliberately removed by #3312: deposits without an
    # explicit recipient must fail closed, never fall back to the operator wallet.
    assert not hasattr(bm, "DEFAULT_RECIPIENT"), "operator-wallet fallback must stay removed (#3312)"


def test_no_repick_loop_comments():
    src = Path(__file__).resolve().parents[1] / "src" / "wallet_app" / "bridge" / "bridge_monitor.py"
    text = src.read_text()
    assert "get_pending_deposits" not in text
    assert "mint again AND hand" not in text


def test_generate_eth_address_module_deleted():
    import importlib.util

    assert importlib.util.find_spec("wallet_app.bridge.generate_eth_address") is None


class _FakeCursor:
    def __init__(self, conn: _FakeConn) -> None:
        self._conn = conn

    def execute(self, *args, **kwargs):
        if self._conn.fail_execute:
            raise sqlite3.OperationalError("boom")
        return self

    def executemany(self, *args, **kwargs):
        return self.execute(*args, **kwargs)

    def fetchall(self):
        return []

    def fetchone(self):
        return None

    @property
    def rowcount(self) -> int:
        return 0


class _FakeConn:
    def __init__(self, *, fail_execute: bool = True, integrity_error: bool = False) -> None:
        self.closed = 0
        self.fail_execute = fail_execute
        self.integrity_error = integrity_error

    def cursor(self):
        return _FakeCursor(self)

    def execute(self, *args, **kwargs):
        return _FakeCursor(self).execute(*args, **kwargs)

    def commit(self) -> None:
        pass

    def close(self) -> None:
        self.closed += 1


def _patch_connect(monkeypatch: pytest.MonkeyPatch, conn: _FakeConn) -> None:
    from wallet_app.bridge import bridge_db_deposits as deposits

    monkeypatch.setattr(deposits, "_connect_db", lambda: conn)


@pytest.mark.parametrize(
    "call",
    [
        lambda d: d.get_pending_deposits(),
        lambda d: d.get_deposit_by_tx_hash("0xabc"),
        lambda d: d.get_deposit_by_id("deposit_x"),
        lambda d: d.get_all_deposits(),
        lambda d: d.get_deposits_by_status("pending"),
        lambda d: d.get_deposits_by_recipient("0xabc"),
        lambda d: d.update_deposit_status("deposit_x", "pending"),
        lambda d: d.update_deposit_tx_hash("deposit_x", "0xait"),
    ],
)
def test_helpers_close_conn_on_execute_error(monkeypatch: pytest.MonkeyPatch, call):
    from wallet_app.bridge import bridge_db_deposits as deposits

    conn = _FakeConn(fail_execute=True)
    _patch_connect(monkeypatch, conn)

    with pytest.raises(sqlite3.OperationalError):
        call(deposits)
    assert conn.closed == 1, "connection leaked on execute error"


def test_insert_deposit_closes_once_on_integrity_error(monkeypatch: pytest.MonkeyPatch):
    from wallet_app.bridge import bridge_db_deposits as deposits

    class _IntegrityCursor(_FakeCursor):
        def execute(self, *args, **kwargs):
            raise sqlite3.IntegrityError("UNIQUE constraint failed")

    conn = _FakeConn()
    conn.cursor = lambda: _IntegrityCursor(conn)  # type: ignore[method-assign]
    _patch_connect(monkeypatch, conn)

    with pytest.raises(ValueError, match="already exists"):
        deposits.insert_deposit("0xeth", "0xfrom", 1, 100)  # type: ignore[arg-type]
    assert conn.closed == 1, "double-close or leak on IntegrityError"


def test_getters_still_work_on_real_db(tmp_path, monkeypatch):
    from wallet_app.bridge import bridge_db
    from wallet_app.bridge import bridge_db_deposits as deposits

    db_path = tmp_path / "bridge.db"
    monkeypatch.setattr(bridge_db, "DB_PATH", str(db_path))
    bridge_db.init_db()

    deposit_id = deposits.insert_deposit("0xreal1", "0xfrom", 1, 100, recipient="0x" + "d" * 40)
    assert deposits.get_deposit_by_id(deposit_id)["status"] == "pending"
    assert deposits.get_pending_deposits()[0]["id"] == deposit_id
    assert deposits.get_deposit_by_tx_hash("0xreal1")["id"] == deposit_id
    assert deposits.get_all_deposits()[0]["id"] == deposit_id
    assert deposits.get_deposits_by_status("pending")[0]["id"] == deposit_id
    assert deposits.get_deposits_by_recipient("0x" + "D" * 40)[0]["id"] == deposit_id
    assert deposits.update_deposit_status(deposit_id, "verified") is True
    assert deposits.update_deposit_tx_hash(deposit_id, "0xait1", expected_statuses={"verified"}) is True
