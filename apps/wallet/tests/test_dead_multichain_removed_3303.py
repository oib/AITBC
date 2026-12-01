"""Pins for #3303: dead multi-chain stack removed, persistent_service fixes.

The chain/ package, in-memory keystore service and the ``python -m wallet_app``
entry point carried key-handling defects a re-enable would inherit; they are
deleted rather than fixed. persistent_service.update_metadata now initializes
the schema, get_statistics compares like-for-like ISO timestamps, and
backup_keystore restricts the key-bearing copy to 0600.
"""

from __future__ import annotations

import importlib.util
import sqlite3
import stat
from datetime import UTC, datetime
from pathlib import Path

import pytest

import wallet_app
from wallet_app.keystore import persistent_service
from wallet_app.keystore.persistent_service import PersistentKeystoreService

from .conftest import TEST_PASSWORD

_SRC = Path(wallet_app.__file__).parent


def test_chain_package_removed() -> None:
    assert not (_SRC / "chain").exists()
    assert importlib.util.find_spec("wallet_app.chain") is None


def test_package_main_entry_removed() -> None:
    assert not (_SRC / "__main__.py").exists()
    assert importlib.util.find_spec("wallet_app.__main__") is None


def test_in_memory_keystore_removed() -> None:
    assert not (_SRC / "keystore" / "service.py").exists()
    with pytest.raises(ModuleNotFoundError):
        importlib.import_module("wallet_app.keystore.service")


def test_commented_chain_surface_gone() -> None:
    api_rest = (_SRC / "api_rest.py").read_text()
    assert "Multi-Chain Endpoints" not in api_rest
    assert "ChainManager" not in api_rest
    assert "chain_aware" not in api_rest

    deps = (_SRC / "deps.py").read_text()
    assert "get_chain_manager" not in deps
    assert "chain_manager" not in deps


@pytest.fixture
def ks(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> PersistentKeystoreService:
    # The service rejects db_path outside the CWD (directory-traversal guard).
    monkeypatch.chdir(tmp_path)
    return PersistentKeystoreService(db_path=tmp_path / "keystore.db")


def test_update_metadata_initializes_schema(ks: PersistentKeystoreService) -> None:
    # Before the fix this connected to a nonexistent DB, creating a stray
    # schema-less file and silently returning False.
    assert ks.update_metadata("ghost", {"k": "v"}) is False
    conn = sqlite3.connect(ks.db_path)
    try:
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    finally:
        conn.close()
    assert "wallets" in tables
    assert "wallet_access_log" in tables


def test_update_metadata_persists(ks: PersistentKeystoreService) -> None:
    ks.create_wallet("alice", TEST_PASSWORD)
    assert ks.update_metadata("alice", {"note": "updated"}) is True
    record = ks.get_wallet("alice")
    assert record is not None
    assert record.metadata.get("note") == "updated"


def test_get_statistics_24h_window_compares_iso(ks: PersistentKeystoreService, monkeypatch: pytest.MonkeyPatch) -> None:
    class _FixedDatetime(datetime):
        @classmethod
        def now(cls, tz=None):  # type: ignore[override]
            return datetime(2026, 12, 1, 12, 0, 0, tzinfo=UTC)

    monkeypatch.setattr(persistent_service, "datetime", _FixedDatetime)

    ks.create_wallet("alice", TEST_PASSWORD)  # created_at = fixed now -> recent
    conn = sqlite3.connect(ks.db_path)
    try:
        # Recent (1h before fixed now), same-date-but-before-cutoff, and old.
        for ts in (
            "2026-12-01T11:00:00+00:00",  # 1h ago -> counts
            "2026-11-30T13:00:00+00:00",  # 23h ago -> counts
            "2026-11-30T10:00:00+00:00",  # 26h ago -> must NOT count
            "2026-11-20T00:00:00+00:00",  # old -> must NOT count
        ):
            conn.execute(
                "INSERT INTO wallet_access_log (wallet_id, action, timestamp, success, ip_address)"
                " VALUES ('alice', 'sign', ?, 1, NULL)",
                (ts,),
            )
        conn.commit()
    finally:
        conn.close()

    stats = ks.get_statistics()
    assert stats["created_last_24h"] == 1
    # 2 recent fixture rows + the 'create' access log entry create_wallet writes.
    assert stats["access_last_24h"] == 3


def test_backup_keystore_is_owner_only(ks: PersistentKeystoreService, tmp_path: Path) -> None:
    ks.create_wallet("alice", TEST_PASSWORD)
    backup = tmp_path / "backup" / "keystore.db"
    backup.parent.mkdir()

    assert ks.backup_keystore(backup) is True
    assert stat.S_IMODE(backup.stat().st_mode) == 0o600

    conn = sqlite3.connect(backup)
    try:
        rows = conn.execute("SELECT wallet_id FROM wallets").fetchall()
    finally:
        conn.close()
    assert rows == [("alice",)]


def test_backup_keystore_initializes_schema(ks: PersistentKeystoreService, tmp_path: Path) -> None:
    # Fresh service: backup must not mint a schema-less copy of a stray DB.
    backup = tmp_path / "empty-backup.db"
    assert ks.backup_keystore(backup) is True
    conn = sqlite3.connect(backup)
    try:
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    finally:
        conn.close()
    assert "wallets" in tables
