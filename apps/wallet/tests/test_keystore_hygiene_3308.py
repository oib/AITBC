"""#3308 pins: keystore path allowlist, per-process singletons, log retention."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

import wallet_app.deps as deps
import wallet_app.ledger_mock.sqlite_adapter as sqlite_adapter
import wallet_app.keystore.persistent_service as persistent_service
from wallet_app.ledger_mock import SQLiteLedgerAdapter
from wallet_app.keystore.persistent_service import PersistentKeystoreService
from wallet_app.settings import settings


def test_path_allowlist_rejects_string_prefix_sibling(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """…/aitbc-other must not pass for a …/aitbc allowlist entry."""
    cwd = tmp_path / "a"
    cwd.mkdir()
    evil = tmp_path / "a-evil"
    monkeypatch.chdir(cwd)
    with pytest.raises(ValueError, match="Invalid database path"):
        PersistentKeystoreService(db_path=evil / "k.db")
    assert not evil.exists()


def test_path_allowlist_rejects_var_lib_prefix_sibling() -> None:
    """/var/lib/aitbc-other/x is not inside /var/lib/aitbc."""
    with pytest.raises(ValueError, match="Invalid database path"):
        PersistentKeystoreService(db_path=Path("/var/lib/aitbc-other/x/k.db"))


def test_path_allowlist_accepts_cwd_and_data(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    svc = PersistentKeystoreService(db_path=tmp_path / "data" / "k.db")
    assert svc.db_path == (tmp_path / "data" / "k.db").resolve()


def test_get_keystore_and_ledger_are_process_singletons(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(deps, "_keystore_instance", None)
    monkeypatch.setattr(deps, "_ledger_instance", None)
    k1 = deps.get_keystore(settings)
    k2 = deps.get_keystore(settings)
    assert k1 is k2
    ledger1 = deps.get_ledger(settings)
    ledger2 = deps.get_ledger(settings)
    assert ledger1 is ledger2


def test_access_log_is_capped(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(persistent_service, "_ACCESS_LOG_MAX_ROWS", 5)
    svc = PersistentKeystoreService(db_path=tmp_path / "keystore.db")
    svc._ensure_initialized()
    for i in range(8):
        svc._log_access("w1", f"action-{i}", True)
    conn = sqlite3.connect(tmp_path / "keystore.db")
    try:
        rows = conn.execute("SELECT action FROM wallet_access_log ORDER BY id").fetchall()
    finally:
        conn.close()
    assert [r[0] for r in rows] == [f"action-{i}" for i in range(3, 8)]


def test_wallet_events_are_capped(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sqlite_adapter, "_EVENTS_MAX_ROWS", 5)
    ledger = SQLiteLedgerAdapter(tmp_path / "ledger.db")
    for i in range(8):
        ledger.record_event("w1", f"evt-{i}", {})
    events = list(ledger.list_events("w1"))
    assert [e.event_type for e in events] == [f"evt-{i}" for i in range(3, 8)]
