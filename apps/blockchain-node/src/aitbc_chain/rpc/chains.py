"""RPC handlers for multi-chain management (v0.6.4).

Provides endpoints to start/stop secondary chains, list all chain
instances managed by the MultiChainManager, and back up / restore the
per-chain ``chain.db`` files (#4126).
"""

from __future__ import annotations

import gzip
import hashlib
import os
import re
import sqlite3
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from fastapi import HTTPException
from pydantic import BaseModel

from ..config import settings
from ..logger import get_logger
from ..network.multi_chain_manager import ChainStatus, get_multi_chain_manager, is_valid_chain_id

_logger = get_logger(__name__)


class ChainActionRequest(BaseModel):
    """Request model for chain start/stop actions."""

    chain_id: str
    chain_type: str = "micro"  # "bilateral" or "micro"


class ChainActionResponse(BaseModel):
    """Response model for chain start/stop actions."""

    success: bool
    chain_id: str
    message: str = ""


async def start_chain(request: ChainActionRequest) -> ChainActionResponse:
    """Start a secondary chain instance."""
    mgr = get_multi_chain_manager()
    if mgr is None:
        raise HTTPException(status_code=503, detail="Multi-chain manager not available")
    # chain_id becomes a data-dir path component — reject traversal or
    # oversized ids before they reach MultiChainManager (#3876).
    if not is_valid_chain_id(request.chain_id):
        raise HTTPException(status_code=400, detail=f"Invalid chain_id: {request.chain_id!r}")
    from ..network.multi_chain_manager import ChainType

    try:
        chain_type = ChainType(request.chain_type)
    except ValueError:
        raise HTTPException(status_code=400, detail=f"Invalid chain_type: {request.chain_type}") from None
    # #4076: the manager's refusals ("already exists", "default chain") used
    # to fall through to ChainActionResponse(success=False, message=None) —
    # error_message stays None on a refusal, so pydantic raised
    # ValidationError and the caller got a 503 that looked like an outage.
    # Deterministic refusals are 4xx here, before the response model runs.
    if request.chain_id == mgr.default_chain_id:
        raise HTTPException(status_code=409, detail="Cannot start the default chain (already running)")
    existing = mgr.get_chain_status(request.chain_id)
    if existing is not None and existing.status != ChainStatus.ERROR:
        raise HTTPException(
            status_code=409,
            detail=f"Chain {request.chain_id} already exists (status: {existing.status.value})",
        )
    success = await mgr.start_chain(request.chain_id, chain_type=chain_type)
    if success:
        return ChainActionResponse(success=True, chain_id=request.chain_id, message="Chain started successfully")
    chain = mgr.get_chain_status(request.chain_id)
    msg = chain.error_message if chain and chain.error_message else "Chain start failed"
    return ChainActionResponse(success=False, chain_id=request.chain_id, message=msg)


async def stop_chain(request: ChainActionRequest) -> ChainActionResponse:
    """Stop a secondary chain instance."""
    mgr = get_multi_chain_manager()
    if mgr is None:
        raise HTTPException(status_code=503, detail="Multi-chain manager not available")
    if not is_valid_chain_id(request.chain_id):
        raise HTTPException(status_code=400, detail=f"Invalid chain_id: {request.chain_id!r}")
    # #4076: same refusal-crash as start_chain — see the comment there.
    if request.chain_id == mgr.default_chain_id:
        raise HTTPException(status_code=409, detail="Cannot stop the default chain")
    existing = mgr.get_chain_status(request.chain_id)
    if existing is None:
        raise HTTPException(status_code=404, detail=f"Unknown chain: {request.chain_id}")
    success = await mgr.stop_chain(request.chain_id)
    if success:
        return ChainActionResponse(success=True, chain_id=request.chain_id, message="Chain stopped successfully")
    chain = mgr.get_chain_status(request.chain_id)
    if chain is not None and chain.error_message:
        msg = chain.error_message
    elif chain is not None:
        msg = f"Chain stop refused (status: {chain.status.value})"
    else:
        msg = f"Unknown chain: {request.chain_id}"
    return ChainActionResponse(success=False, chain_id=request.chain_id, message=msg)


def list_chains() -> dict[str, Any]:
    """List all chain instances managed by the MultiChainManager."""
    mgr = get_multi_chain_manager()
    if mgr is None:
        raise HTTPException(status_code=503, detail="Multi-chain manager not available")
    chains = []
    for chain in mgr.get_all_chains():
        chains.append(
            {
                "chain_id": chain.chain_id,
                "chain_type": chain.chain_type.value,
                "status": chain.status.value,
                "rpc_port": chain.rpc_port,
                "p2p_port": chain.p2p_port,
                "started_at": chain.started_at,
                "error_message": chain.error_message,
            }
        )
    return {"chains": chains, "total": len(chains)}


# ---------------------------------------------------------------------------
# Chain database backup / restore (#4126)
#
# The CLI's ``aitbc blockchain backup|restore`` historically targeted an
# ``/api/*`` admin surface that does not exist on the chain RPC — every call
# 404'd. These handlers implement the operation on the node itself using the
# sqlite3 backup API (a consistent snapshot of a live database, the same
# mechanism scripts/maintenance/aitbc-backup.sh uses).
# ---------------------------------------------------------------------------


class ChainBackupRequest(BaseModel):
    """Request model for chain DB backup."""

    backup_path: str  # directory on the node that receives the artifact
    compress: bool = False  # gzip the resulting .db into .db.gz
    verify: bool = False  # run PRAGMA quick_check on the artifact


class ChainRestoreRequest(BaseModel):
    """Request model for chain DB restore."""

    backup_file: str  # node-local path to a .db / .db.gz backup artifact
    chain_id: str | None = None  # inferred from the artifact name when omitted
    verify: bool = False  # quick_check the artifact before applying it
    force: bool = False  # override the running-chain refusal (operator escape hatch)
    allow_foreign: bool = False  # accept an artifact whose blocks carry another chain_id (#4200)


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _quick_check(db_path: Path) -> bool:
    """True when sqlite reports the database is intact."""
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        try:
            row = conn.execute("PRAGMA quick_check").fetchone()
            return row is not None and row[0] == "ok"
        finally:
            conn.close()
    except sqlite3.Error:
        return False


def backup_chain_db(chain_id: str, request: ChainBackupRequest) -> dict[str, Any]:
    """Snapshot ``DATA_DIR/data/<chain_id>/chain.db`` into *backup_path*.

    Uses the sqlite3 backup API so the artifact is consistent even while
    the chain is live. Returns the artifact path, sizes, and sha256.
    """
    if not is_valid_chain_id(chain_id):
        raise HTTPException(status_code=400, detail=f"Invalid chain_id: {chain_id!r}")
    backup_dir = Path(request.backup_path.strip())
    if not str(backup_dir) or backup_dir == Path("."):
        raise HTTPException(status_code=400, detail="backup_path directory is required")
    db_path = settings.get_db_path(chain_id)
    if not db_path.is_file() or db_path.stat().st_size == 0:
        raise HTTPException(status_code=404, detail=f"No chain database for {chain_id!r} at {db_path}")
    try:
        backup_dir.mkdir(parents=True, exist_ok=True)
        plain = backup_dir / f"{chain_id}_{datetime.now(UTC).strftime('%Y%m%dT%H%M%SZ')}.db"
        _backup_into(db_path, plain)
        verification: bool | None = None
        if request.verify:
            verification = _quick_check(plain)
            if not verification:
                plain.unlink(missing_ok=True)
                raise HTTPException(status_code=500, detail="Backup artifact failed quick_check")
        artifact = plain
        if request.compress:
            compressed = plain.with_name(plain.name + ".gz")
            with plain.open("rb") as fin, gzip.open(compressed, "wb") as fout:
                while chunk := fin.read(1024 * 1024):
                    fout.write(chunk)
            plain.unlink()
            artifact = compressed
        _logger.info("Backed up chain %s to %s", chain_id, artifact)
        return {
            "chain_id": chain_id,
            "backup_file": str(artifact),
            "original_size_mb": round(db_path.stat().st_size / (1024 * 1024), 1),
            "backup_size_mb": round(artifact.stat().st_size / (1024 * 1024), 1),
            "checksum": _sha256_file(artifact),
            "verification_passed": verification,
        }
    except HTTPException:
        raise
    except (OSError, sqlite3.Error, EOFError) as e:
        _logger.error("Chain backup failed for %s: %s", chain_id, e)
        raise HTTPException(status_code=500, detail=f"Chain backup failed: {e}") from e


_BACKUP_NAME_TS = re.compile(r"^(.+)_\d{8}T\d{6}Z$")
_BACKUP_NAME_OPERATOR = re.compile(r"^chain_(.+)_chain$")


def _chain_id_from_backup_name(name: str) -> str | None:
    """Best-effort chain id from a backup artifact filename.

    Recognizes this endpoint's ``<chain_id>_<UTCts>.db[.gz]`` artifacts and
    the operator script's ``chain_<chain_id>_chain.db.gz`` snapshots.
    """
    stem = name
    for suffix in (".db.gz", ".db", ".sqlite.gz", ".sqlite", ".gz"):
        if stem.endswith(suffix):
            stem = stem[: -len(suffix)]
            break
    match = _BACKUP_NAME_OPERATOR.match(stem) or _BACKUP_NAME_TS.match(stem)
    return match.group(1) if match else None


# #4201: gunzip with a hard decompressed-size cap and stage on the data
# volume. Fleet nodes keep /tmp on an 8 GiB tmpfs while the RPC unit runs
# MemoryMax=1G, so an unbounded decompress of a small .gz artifact can
# fill tmpfs or OOM the worker. Override via env for unusually large chains.
_RESTORE_MAX_DECOMPRESSED_BYTES = int(os.getenv("CHAIN_RESTORE_MAX_DECOMPRESSED_BYTES", str(8 * 1024**3)))


def _materialize_backup(backup_file: str, stage_dir: Path) -> tuple[Path, bool]:
    """Return (path-to-plain-sqlite, is-temp) for a possibly-gzipped artifact.

    Gzipped artifacts decompress into *stage_dir* (the chain's data dir —
    real disk, not tmpfs) with a running byte cap; past the cap the partial
    file is removed and the restore refused.
    """
    src = Path(backup_file)
    if src.name.endswith(".gz"):
        tmp = tempfile.NamedTemporaryFile(prefix="aitbc-restore-", suffix=".db", dir=stage_dir, delete=False)
        tmp.close()
        tmp_path = Path(tmp.name)
        try:
            total = 0
            with gzip.open(src, "rb") as fin, tmp_path.open("wb") as fout:
                while chunk := fin.read(1024 * 1024):
                    total += len(chunk)
                    if total > _RESTORE_MAX_DECOMPRESSED_BYTES:
                        raise HTTPException(
                            status_code=400,
                            detail=(
                                f"Backup artifact decompresses past the "
                                f"{_RESTORE_MAX_DECOMPRESSED_BYTES}-byte cap "
                                f"(CHAIN_RESTORE_MAX_DECOMPRESSED_BYTES)"
                            ),
                        )
                    fout.write(chunk)
        except Exception:
            tmp_path.unlink(missing_ok=True)
            raise
        return tmp_path, True
    return src, False


def _count_blocks(db_path: Path, chain_id: str | None = None) -> int | None:
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        try:
            if chain_id is None:
                row = conn.execute('SELECT COUNT(*) FROM "block"').fetchone()
            else:
                row = conn.execute('SELECT COUNT(*) FROM "block" WHERE chain_id = ?', (chain_id,)).fetchone()
            return int(row[0]) if row else 0
        finally:
            conn.close()
    except sqlite3.Error:
        return None


def _artifact_chain_mismatch(db_path: Path, chain_id: str) -> str | None:
    """Why *db_path* is not a backup of *chain_id*, or None when it is.

    #4200: restore used to accept any sqlite file — a backup of another
    chain (or any sqlite DB at all) replaced the target with a 200. The
    artifact must have a ``block`` table with a ``chain_id`` column and no
    rows carrying a different chain id. An empty ``block`` table is
    unverifiable and also refused — ``allow_foreign`` is the override.
    """
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        try:
            table = conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='block'").fetchone()
            if table is None:
                return "artifact has no block table — not a chain database"
            columns = {row[1] for row in conn.execute('PRAGMA table_info("block")')}
            if "chain_id" not in columns:
                return "artifact block table has no chain_id column — not a chain database"
            foreign = conn.execute(
                'SELECT COUNT(*) FROM "block" WHERE chain_id IS NULL OR chain_id <> ?',
                (chain_id,),
            ).fetchone()
            foreign_count = int(foreign[0]) if foreign else 0
            if foreign_count:
                return f"{foreign_count} block rows carry a different chain_id (artifact is not {chain_id!r})"
            total = conn.execute('SELECT COUNT(*) FROM "block"').fetchone()
            if not total or int(total[0]) == 0:
                return "artifact block table is empty — cannot verify it belongs to this chain"
            return None
        finally:
            conn.close()
    except sqlite3.Error as exc:
        return f"artifact is not a readable chain database: {exc}"


def _assert_restore_allowed(chain_id: str, force: bool) -> None:
    """409 while the chain's proposer is live unless *force* is set.

    #4199: a missing MultiChainManager used to return silently — the same
    state where the sibling routes (list/start/stop) answer 503 — so a
    restore could overwrite a live chain.db with no running-chain check
    at all. Refuse 503 like the siblings unless *force* overrides.
    """
    mgr = get_multi_chain_manager()
    if mgr is None:
        if force:
            return
        raise HTTPException(status_code=503, detail="Multi-chain manager not available")
    status = mgr.get_chain_status(chain_id)
    if status is not None and status.status in (ChainStatus.RUNNING, ChainStatus.STARTING, ChainStatus.STOPPING) and not force:
        raise HTTPException(
            status_code=409,
            detail=f"Chain {chain_id} is {status.status.value}; stop it first or pass force=true",
        )


def _backup_into(src_db: Path, target_db: Path) -> None:
    """Copy *src_db* over *target_db* via the sqlite3 backup API."""
    src = sqlite3.connect(f"file:{src_db}?mode=ro", uri=True)
    try:
        dst = sqlite3.connect(target_db)
        try:
            src.backup(dst)
        finally:
            dst.close()
    finally:
        src.close()


def restore_chain_db(request: ChainRestoreRequest) -> dict[str, Any]:
    """Restore a chain database artifact into ``DATA_DIR/data/<chain_id>/``.

    Refuses while the chain's proposer is live (RUNNING/STARTING/STOPPING)
    unless ``force`` is set — a mid-write restore interleaves with the
    proposer's transactions. The sqlite3 backup API is used for the copy so
    the target ends up a consistent database.
    """
    chain_id = request.chain_id or _chain_id_from_backup_name(Path(request.backup_file).name)
    if not chain_id or not is_valid_chain_id(chain_id):
        raise HTTPException(
            status_code=400,
            detail="chain_id is required (could not infer it from the backup filename)",
        )
    src_path = Path(request.backup_file)
    if not src_path.is_file():
        raise HTTPException(status_code=404, detail=f"Backup file not found: {request.backup_file}")
    _assert_restore_allowed(chain_id, request.force)
    target = settings.get_db_path(chain_id)
    target.parent.mkdir(parents=True, exist_ok=True)
    try:
        # Stage decompression beside the target DB — the data volume, not
        # the system temp dir (#4201).
        plain_src, is_temp = _materialize_backup(str(src_path), target.parent)
    except (OSError, EOFError) as e:
        raise HTTPException(status_code=400, detail=f"Cannot read backup artifact: {e}") from e
    artifact_ok: bool | None = None
    try:
        # #4200: the artifact must be a backup of THIS chain — refuse any
        # sqlite file whose block rows carry a different chain_id (or no
        # chain schema at all) unless the operator overrides explicitly.
        mismatch = _artifact_chain_mismatch(plain_src, chain_id)
        if mismatch and not request.allow_foreign:
            raise HTTPException(status_code=400, detail=f"Refusing to restore {chain_id!r}: {mismatch}")
        if request.verify:
            artifact_ok = _quick_check(plain_src)
            if not artifact_ok:
                raise HTTPException(status_code=400, detail="Backup artifact failed quick_check")
        _backup_into(plain_src, target)
    except HTTPException:
        raise
    except (OSError, sqlite3.Error, EOFError) as e:
        _logger.error("Chain restore failed for %s: %s", chain_id, e)
        raise HTTPException(status_code=500, detail=f"Chain restore failed: {e}") from e
    finally:
        if is_temp:
            plain_src.unlink(missing_ok=True)
    blocks = _count_blocks(target, chain_id)
    _logger.info("Restored chain %s from %s", chain_id, src_path)
    return {
        "chain_id": chain_id,
        "backup_file": str(src_path),
        "blocks_restored": blocks,
        "verification_passed": artifact_ok,
    }
