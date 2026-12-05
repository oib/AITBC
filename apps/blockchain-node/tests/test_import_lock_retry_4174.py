"""AUDIT-BN-FORCE-SYNC-IMPORT-SQLITE-LOCK-TAIL-1 (#4174): the wipe+insert
import holds one write transaction for the whole import while a live node
keeps committing gossip-imported blocks; WAL's single-writer rule plus a
stale read snapshot surface as an instant "database is locked"
(SQLITE_BUSY_SNAPSHOT) that busy_timeout cannot absorb. Both import paths
(document + streamed NDJSON) now retry the whole apply on a fresh session
with linear backoff — same failure class as #2261.
"""

import json
import sqlite3
from pathlib import Path
from unittest.mock import Mock

import pytest
from sqlalchemy.exc import OperationalError
from sqlmodel import create_engine

from aitbc_chain.metadata import chain_metadata
from aitbc_chain.rpc import sync as rpc_sync


def _lock_error() -> OperationalError:
    return OperationalError("INSERT INTO blocks ...", {}, Exception("database is locked"))


def test_is_sqlite_lock_error_matches_wrapped_operational_error():
    assert rpc_sync._is_sqlite_lock_error(_lock_error())


def test_is_sqlite_lock_error_matches_table_locked_variant():
    table_locked = OperationalError("DELETE ...", {}, Exception("database table is locked"))
    assert rpc_sync._is_sqlite_lock_error(table_locked)


def test_is_sqlite_lock_error_rejects_other_errors():
    assert not rpc_sync._is_sqlite_lock_error(OperationalError("INSERT ...", {}, Exception("no such table: blocks")))
    assert not rpc_sync._is_sqlite_lock_error(RuntimeError("unrelated failure"))


def test_apply_chain_import_with_lock_retry_retries_then_succeeds(monkeypatch):
    sleeps = []
    monkeypatch.setattr(rpc_sync.time, "sleep", sleeps.append)
    apply = Mock(side_effect=[_lock_error(), {"success": True, "imported_blocks": 3}])

    result = rpc_sync._apply_chain_import_with_lock_retry(apply)

    assert result == {"success": True, "imported_blocks": 3}
    assert apply.call_count == 2
    assert sleeps == [rpc_sync._IMPORT_LOCK_BACKOFF_S]


def test_apply_chain_import_with_lock_retry_reraises_non_lock_error(monkeypatch):
    monkeypatch.setattr(rpc_sync.time, "sleep", Mock())
    apply = Mock(side_effect=OperationalError("INSERT ...", {}, Exception("no such table: blocks")))

    with pytest.raises(OperationalError):
        rpc_sync._apply_chain_import_with_lock_retry(apply)
    assert apply.call_count == 1


def test_apply_chain_import_with_lock_retry_gives_up_after_bounded_attempts(monkeypatch):
    sleeps = []
    monkeypatch.setattr(rpc_sync.time, "sleep", sleeps.append)
    apply = Mock(side_effect=_lock_error())

    with pytest.raises(OperationalError):
        rpc_sync._apply_chain_import_with_lock_retry(apply)

    assert apply.call_count == rpc_sync._IMPORT_LOCK_ATTEMPTS
    assert sleeps == [rpc_sync._IMPORT_LOCK_BACKOFF_S * i for i in range(1, rpc_sync._IMPORT_LOCK_ATTEMPTS)]


def _write_spool(spool: Path, chain_id: str) -> Path:
    """Same on-disk shape _fetch_peer_chain_export_ndjson produces (#4075)."""
    spool.mkdir(parents=True, exist_ok=True)
    (spool / "header.json").write_text(json.dumps({"type": "header", "chain_id": chain_id, "block_count": 1}))
    for section in rpc_sync._NDJSON_SECTIONS:
        (spool / f"{section}.jsonl").write_text("")
    return spool


def _patch_import_internals(monkeypatch, apply: Mock) -> None:
    monkeypatch.setattr(rpc_sync.time, "sleep", Mock())
    monkeypatch.setattr(rpc_sync, "get_chain_id", lambda cid=None: cid or "chain-x")
    monkeypatch.setattr(rpc_sync, "_dedupe_import_blocks", Mock(return_value=[{"height": 1}]))
    monkeypatch.setattr(rpc_sync, "_validate_import_records", Mock())
    monkeypatch.setattr(rpc_sync, "_apply_chain_import", apply)


def test_import_streamed_chain_retries_with_fresh_row_iterators(monkeypatch, tmp_path):
    """A lock failure mid-apply must re-open the single-use .jsonl iterators —
    the second attempt cannot reuse the exhausted first-attempt generators."""
    apply = Mock(side_effect=[_lock_error(), {"success": True, "imported_blocks": 1}])
    _patch_import_internals(monkeypatch, apply)

    spool = _write_spool(tmp_path / "spool", "chain-x")
    result = rpc_sync._import_streamed_chain(spool)

    assert result["success"] is True
    assert apply.call_count == 2
    first_accounts, first_txs = apply.call_args_list[0].args[2], apply.call_args_list[0].args[3]
    second_accounts, second_txs = apply.call_args_list[1].args[2], apply.call_args_list[1].args[3]
    assert first_accounts is not second_accounts
    assert first_txs is not second_txs
    # Both attempts target the same chain/blocks — the retry is idempotent
    # wipe+insert, not a partial resume.
    assert apply.call_args_list[0].args[:2] == apply.call_args_list[1].args[:2]


def test_import_chain_data_retries_apply(monkeypatch):
    """The document import path shares the same wipe+insert race (#4174)."""
    apply = Mock(side_effect=[_lock_error(), {"success": True, "imported_blocks": 1}])
    _patch_import_internals(monkeypatch, apply)

    result = rpc_sync._import_chain_data(
        {
            "chain_id": "chain-x",
            "blocks": [{"height": 1}],
            "accounts": [{"address": "0xabc"}],
            "transactions": [],
        }
    )

    assert result["success"] is True
    assert apply.call_count == 2


def test_import_streamed_chain_surfaces_lock_error_after_retries(monkeypatch, tmp_path):
    apply = Mock(side_effect=_lock_error())
    _patch_import_internals(monkeypatch, apply)

    spool = _write_spool(tmp_path / "spool", "chain-x")
    with pytest.raises(OperationalError):
        rpc_sync._import_streamed_chain(spool)
    assert apply.call_count == rpc_sync._IMPORT_LOCK_ATTEMPTS


def test_is_sqlite_lock_error_matches_real_sqlite_busy(tmp_path):
    """End-to-end detector check: a genuine sqlite lock surfaces through
    SQLAlchemy as OperationalError and must be recognised (#4174)."""
    db_path = tmp_path / "lock_probe.db"
    engine = create_engine(f"sqlite:///{db_path}", connect_args={"timeout": 0.05, "check_same_thread": False})
    chain_metadata.create_all(engine)

    blocker = sqlite3.connect(db_path, isolation_level=None)
    blocker.execute("BEGIN IMMEDIATE")
    try:
        with engine.connect() as conn:
            with pytest.raises(OperationalError) as excinfo:
                conn.exec_driver_sql("CREATE TABLE probe (id INTEGER)")
            assert rpc_sync._is_sqlite_lock_error(excinfo.value)
    finally:
        blocker.execute("ROLLBACK")
        blocker.close()
        engine.dispose()
