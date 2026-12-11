"""Pins for CHAIN-DB-BACKUP-ENDPOINT-MISSING-1 (#4126).

``POST /rpc/chains/{id}/backup`` and ``POST /rpc/chains/restore`` implement
the chain-DB snapshot/restore the CLI's ``aitbc blockchain backup|restore``
always meant to call (the ``/api/*`` admin surface was never built — every
call 404'd). Backups use the sqlite3 backup API, the same consistency
mechanism as scripts/maintenance/aitbc-backup.sh.
"""

from __future__ import annotations

import gzip
import sqlite3
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

import aitbc_chain.config as config_module
from aitbc_chain.network.multi_chain_manager import ChainStatus
from aitbc_chain.rpc import chains as chains_rpc
from aitbc_chain.rpc.chains import (
    ChainBackupRequest,
    ChainRestoreRequest,
    _chain_id_from_backup_name,
    backup_chain_db,
    restore_chain_db,
)


def _make_chain_db(data_dir: Path, chain_id: str, blocks: int = 3) -> Path:
    db = data_dir / "data" / chain_id / "chain.db"
    db.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db)
    try:
        conn.execute('CREATE TABLE "block" (height INTEGER PRIMARY KEY, chain_id TEXT, hash TEXT)')
        conn.executemany(
            'INSERT INTO "block" (height, chain_id, hash) VALUES (?, ?, ?)',
            [(i, chain_id, f"h{i}") for i in range(blocks)],
        )
        conn.commit()
    finally:
        conn.close()
    return db


def _block_count(db: Path) -> int:
    conn = sqlite3.connect(db)
    try:
        return conn.execute('SELECT COUNT(*) FROM "block"').fetchone()[0]
    finally:
        conn.close()


@pytest.fixture
def data_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(config_module, "DATA_DIR", tmp_path)
    return tmp_path


@pytest.fixture(autouse=True)
def _manager_present(monkeypatch: pytest.MonkeyPatch):
    """#4199: restore refuses 503 when the MultiChainManager is missing —
    tests run manager-present (no chain statuses) unless they override."""
    fake = SimpleNamespace(get_chain_status=lambda cid: None)
    monkeypatch.setattr(chains_rpc, "get_multi_chain_manager", lambda: fake)


class TestBackup:
    def test_backup_writes_consistent_db(self, data_dir: Path, tmp_path: Path):
        _make_chain_db(data_dir, "cb-src-4126", blocks=5)
        out = tmp_path / "snapshots"
        result = backup_chain_db("cb-src-4126", ChainBackupRequest(backup_path=str(out), verify=True))
        artifact = Path(result["backup_file"])
        assert artifact.parent == out
        assert artifact.name.startswith("cb-src-4126_") and artifact.name.endswith(".db")
        assert _block_count(artifact) == 5
        assert result["chain_id"] == "cb-src-4126"
        assert result["original_size_mb"] >= 0 and result["backup_size_mb"] >= 0
        assert artifact.stat().st_size > 0
        assert len(result["checksum"]) == 64
        assert result["verification_passed"] is True

    def test_backup_compress_gzips_artifact(self, data_dir: Path, tmp_path: Path):
        _make_chain_db(data_dir, "cb-gz-4126")
        result = backup_chain_db("cb-gz-4126", ChainBackupRequest(backup_path=str(tmp_path), compress=True))
        artifact = Path(result["backup_file"])
        assert artifact.name.endswith(".db.gz")
        with gzip.open(artifact, "rb") as fh:
            assert fh.read(16).startswith(b"SQLite format 3")

    def test_backup_rejects_bad_chain_id(self, data_dir: Path, tmp_path: Path):
        with pytest.raises(HTTPException) as exc:
            backup_chain_db("../escape", ChainBackupRequest(backup_path=str(tmp_path)))
        assert exc.value.status_code == 400

    def test_backup_missing_db_is_404(self, data_dir: Path, tmp_path: Path):
        with pytest.raises(HTTPException) as exc:
            backup_chain_db("cb-none-4126", ChainBackupRequest(backup_path=str(tmp_path)))
        assert exc.value.status_code == 404


class TestRestore:
    def test_restore_roundtrip(self, data_dir: Path, tmp_path: Path):
        src_db = _make_chain_db(data_dir, "cb-src-4126", blocks=7)
        backup = backup_chain_db("cb-src-4126", ChainBackupRequest(backup_path=str(tmp_path)))
        # #4200: the artifact's rows carry the source chain_id, so the
        # restore target must be that same chain — cross-chain restores are
        # refused unless allow_foreign is set.
        result = restore_chain_db(ChainRestoreRequest(backup_file=backup["backup_file"], chain_id="cb-src-4126", verify=True))
        assert result["chain_id"] == "cb-src-4126"
        assert result["blocks_restored"] == 7
        assert result["verification_passed"] is True
        assert _block_count(data_dir / "data" / "cb-src-4126" / "chain.db") == 7
        # Source untouched.
        assert _block_count(src_db) == 7

    def test_restore_infers_chain_id_from_artifact_name(self, data_dir: Path, tmp_path: Path):
        _make_chain_db(data_dir, "cb-infer-4126", blocks=2)
        backup = backup_chain_db("cb-infer-4126", ChainBackupRequest(backup_path=str(tmp_path)))
        result = restore_chain_db(ChainRestoreRequest(backup_file=backup["backup_file"]))
        assert result["chain_id"] == "cb-infer-4126"
        assert _block_count(data_dir / "data" / "cb-infer-4126" / "chain.db") == 2

    def test_restore_infers_from_operator_snapshot_name(self, data_dir: Path, tmp_path: Path):
        # #4200: the snapshot's chain must match the chain_id its rows carry.
        src = _make_chain_db(data_dir, "cb-ops2-4126", blocks=4)
        snap = tmp_path / "chain_cb-ops2-4126_chain.db.gz"
        with src.open("rb") as fin, gzip.open(snap, "wb") as fout:
            fout.write(fin.read())
        result = restore_chain_db(ChainRestoreRequest(backup_file=str(snap)))
        assert result["chain_id"] == "cb-ops2-4126"
        assert _block_count(data_dir / "data" / "cb-ops2-4126" / "chain.db") == 4

    def test_restore_missing_file_is_404(self, data_dir: Path):
        with pytest.raises(HTTPException) as exc:
            restore_chain_db(ChainRestoreRequest(backup_file="/nonexistent/x.db", chain_id="cb-x-4126"))
        assert exc.value.status_code == 404

    def test_restore_uninferable_name_is_400(self, data_dir: Path, tmp_path: Path):
        artifact = tmp_path / "mystery.bin"
        artifact.write_bytes(b"not a db")
        with pytest.raises(HTTPException) as exc:
            restore_chain_db(ChainRestoreRequest(backup_file=str(artifact)))
        assert exc.value.status_code == 400

    def test_restore_refuses_running_chain(self, data_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        _make_chain_db(data_dir, "cb-run-4126")
        backup = backup_chain_db("cb-run-4126", ChainBackupRequest(backup_path=str(tmp_path)))
        fake_mgr = SimpleNamespace(get_chain_status=lambda cid: SimpleNamespace(status=ChainStatus.RUNNING))
        monkeypatch.setattr(chains_rpc, "get_multi_chain_manager", lambda: fake_mgr)
        with pytest.raises(HTTPException) as exc:
            restore_chain_db(ChainRestoreRequest(backup_file=backup["backup_file"], chain_id="cb-run-4126"))
        assert exc.value.status_code == 409
        # force overrides for the operator escape hatch.
        result = restore_chain_db(ChainRestoreRequest(backup_file=backup["backup_file"], chain_id="cb-run-4126", force=True))
        assert result["chain_id"] == "cb-run-4126"

    def test_restore_verify_rejects_corrupt_artifact(self, data_dir: Path, tmp_path: Path):
        bad = tmp_path / "cb-bad-4126_20261205T000000Z.db"
        bad.write_bytes(b"this is not sqlite")
        with pytest.raises(HTTPException) as exc:
            restore_chain_db(ChainRestoreRequest(backup_file=str(bad), verify=True))
        assert exc.value.status_code == 400

    # #4201: gunzip is capped and staged on the data volume, not tmpfs.
    def test_materialize_stages_gz_in_given_dir(self, tmp_path: Path):
        payload = tmp_path / "blob.db"
        payload.write_bytes(b"x" * 4096)
        gz = tmp_path / "blob.db.gz"
        with payload.open("rb") as fin, gzip.open(gz, "wb") as fout:
            fout.write(fin.read())
        stage = tmp_path / "stage"
        stage.mkdir()
        plain, is_temp = chains_rpc._materialize_backup(str(gz), stage)
        try:
            assert is_temp is True
            assert plain.parent == stage
            assert plain.read_bytes() == b"x" * 4096
        finally:
            plain.unlink(missing_ok=True)

    def test_restore_gz_refuses_past_decompressed_cap(self, data_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setattr(chains_rpc, "_RESTORE_MAX_DECOMPRESSED_BYTES", 128)
        src = _make_chain_db(data_dir, "cb-cap-4201", blocks=2)
        gz = tmp_path / "cb-cap-4201_20261205T000000Z.db.gz"
        with src.open("rb") as fin, gzip.open(gz, "wb") as fout:
            fout.write(fin.read())
        with pytest.raises(HTTPException) as exc:
            restore_chain_db(ChainRestoreRequest(backup_file=str(gz), chain_id="cb-cap-dst-4201"))
        assert exc.value.status_code == 400
        assert "cap" in exc.value.detail
        # Nothing was restored and no staging file leaked into the data dir.
        assert not (data_dir / "data" / "cb-cap-dst-4201" / "chain.db").exists()
        assert list((data_dir / "data" / "cb-cap-dst-4201").glob("aitbc-restore-*")) == []

    def test_restore_gz_roundtrip_still_works(self, data_dir: Path, tmp_path: Path):
        src = _make_chain_db(data_dir, "cb-gzr-4201", blocks=3)
        gz = tmp_path / "cb-gzr-4201_20261205T000000Z.db.gz"
        with src.open("rb") as fin, gzip.open(gz, "wb") as fout:
            fout.write(fin.read())
        result = restore_chain_db(ChainRestoreRequest(backup_file=str(gz), chain_id="cb-gzr-4201", verify=True))
        assert result["blocks_restored"] == 3
        assert result["verification_passed"] is True

    # #4200: the artifact must be a backup of THIS chain.
    def test_restore_refuses_foreign_chain_artifact(self, data_dir: Path, tmp_path: Path):
        _make_chain_db(data_dir, "cb-other-4200", blocks=5)
        backup = backup_chain_db("cb-other-4200", ChainBackupRequest(backup_path=str(tmp_path)))
        with pytest.raises(HTTPException) as exc:
            restore_chain_db(ChainRestoreRequest(backup_file=backup["backup_file"], chain_id="cb-live-4200"))
        assert exc.value.status_code == 400
        assert "different chain_id" in exc.value.detail
        # The target was never created.
        assert not (data_dir / "data" / "cb-live-4200" / "chain.db").exists()

    def test_restore_allow_foreign_overrides_and_counts_honestly(self, data_dir: Path, tmp_path: Path):
        _make_chain_db(data_dir, "cb-other2-4200", blocks=4)
        backup = backup_chain_db("cb-other2-4200", ChainBackupRequest(backup_path=str(tmp_path)))
        result = restore_chain_db(
            ChainRestoreRequest(backup_file=backup["backup_file"], chain_id="cb-live2-4200", allow_foreign=True)
        )
        assert result["chain_id"] == "cb-live2-4200"
        # blocks_restored counts only rows carrying the target chain_id —
        # the foreign artifact contributes zero.
        assert result["blocks_restored"] == 0

    def test_restore_refuses_non_chain_sqlite(self, data_dir: Path, tmp_path: Path):
        stray = tmp_path / "cb-stray-4200_20261205T000000Z.db"
        conn = sqlite3.connect(stray)
        try:
            conn.execute("CREATE TABLE something_else (id INTEGER)")
            conn.execute("INSERT INTO something_else VALUES (1)")
            conn.commit()
        finally:
            conn.close()
        with pytest.raises(HTTPException) as exc:
            restore_chain_db(ChainRestoreRequest(backup_file=str(stray), chain_id="cb-stray-dst-4200"))
        assert exc.value.status_code == 400
        assert "not a chain database" in exc.value.detail

    def test_restore_refuses_block_table_without_chain_id(self, data_dir: Path, tmp_path: Path):
        legacy = tmp_path / "cb-legacy-4200_20261205T000000Z.db"
        conn = sqlite3.connect(legacy)
        try:
            conn.execute('CREATE TABLE "block" (height INTEGER PRIMARY KEY, hash TEXT)')
            conn.execute('INSERT INTO "block" (height, hash) VALUES (0, "h0")')
            conn.commit()
        finally:
            conn.close()
        with pytest.raises(HTTPException) as exc:
            restore_chain_db(ChainRestoreRequest(backup_file=str(legacy), chain_id="cb-legacy-dst-4200"))
        assert exc.value.status_code == 400
        assert "no chain_id column" in exc.value.detail

    def test_restore_refuses_when_manager_missing(self, data_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        """#4199: no MultiChainManager -> 503 like the sibling routes, unless force."""
        _make_chain_db(data_dir, "cb-nomgr-4199")
        backup = backup_chain_db("cb-nomgr-4199", ChainBackupRequest(backup_path=str(tmp_path)))
        monkeypatch.setattr(chains_rpc, "get_multi_chain_manager", lambda: None)
        with pytest.raises(HTTPException) as exc:
            restore_chain_db(ChainRestoreRequest(backup_file=backup["backup_file"], chain_id="cb-nomgr-4199"))
        assert exc.value.status_code == 503
        assert exc.value.detail == "Multi-chain manager not available"
        # force is the explicit operator override.
        result = restore_chain_db(ChainRestoreRequest(backup_file=backup["backup_file"], chain_id="cb-nomgr-4199", force=True))
        assert result["chain_id"] == "cb-nomgr-4199"


class TestArtifactNameParsing:
    @pytest.mark.parametrize(
        ("name", "expected"),
        [
            ("ait-hub_20261205T153000Z.db", "ait-hub"),
            ("ait-hub_20261205T153000Z.db.gz", "ait-hub"),
            ("chain_ait-hub_chain.db.gz", "ait-hub"),
            ("chain_drill-1_chain.db", "drill-1"),
            ("random.bin", None),
            ("chain.db", None),
        ],
    )
    def test_parse(self, name: str, expected: str | None):
        assert _chain_id_from_backup_name(name) == expected
