from __future__ import annotations

import json
import os
import re
import time
from collections.abc import Generator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sqlalchemy import Column, ColumnDefault, Engine, event, inspect, literal, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import NullPool, QueuePool
from sqlalchemy.sql.dml import Delete, Insert, Update
from sqlmodel import Session, create_engine, select

from aitbc.aitbc_logging import get_logger

# Import all models to ensure they are registered on chain_metadata. Every table this
# package owns has to be imported here, or `create_all` below silently skips it.
from .base_models import (  # noqa: F401
    Account,
    AIJobCancellation,
    Block,
    Bond,
    Escrow,
    IPFSSubscription,
    Receipt,
    SmartContract,
    Transaction,
    Stake,
    AgentStakeRecord,
    AgentStakeMemo,
    BountyContract,
    BountySubmissionRecord,
    AgentIdentity,
    GovernanceProposal,
    GovernanceVote,
    ChainParameterHistory,
    LiquidityPool,
    LiquidityStake,
    LiquidityDistribution,
    MinerRegistry,
    ChainParameter,
    record_chain_parameter_history,
    _to_ait_address,
    canonical_address,
)
from .chain_id import resolve_chain_id
from .config import settings
from .v24_rules import v24_rules_is_active
from .mempool import MempoolEntry  # noqa: F401
from .metadata import chain_metadata
from .state.gpu_resources import EdgeNodeRegistration, GPUAllocation, GPURegistration  # noqa: F401

# Database encryption key (in production, this should come from HSM or secure key storage)
# #3078: the AITBC_DB_KEY env var and its hardcoded "default_encryption_key_…"
# fallback were removed — the variable was read once at import and never
# consumed, while templates presented it as THE chain-DB key. The real path
# is db_encryption_key_path / get_encryption_key() below.

# Registry of chain-specific database engines
_db_temp_paths: dict[str, object] = {}

logger = get_logger(__name__)


def get_encryption_key(key_path: os.PathLike[str] | None) -> bytes | None:
    """Get encryption key from file"""
    if not key_path or not os.path.exists(key_path):
        return None
    with open(key_path, "rb") as f:
        return f.read()


def encrypt_database(db_path: Path, key: bytes) -> None:
    """Encrypt database file"""
    # Real implementation is in database_encryption.py
    # Import and call the actual implementation
    from .database_encryption import encrypt_database as real_encrypt

    real_encrypt(db_path, key)


_engines: dict[str, Engine] = {}
_default_chain_id: str = ""

# One idle connection per chain while ``settings.db_keeper_connection`` is on (see the setting for
# why). Held in a registry so the connection is never garbage-collected, and released by shutdown_db.
_keepers: dict[str, Any] = {}


def _hold_keeper_connection(chain_id: str, engine: Engine) -> None:
    """Open the chain's idle keeper connection, once per process, when the setting is on."""
    if not settings.db_keeper_connection or chain_id in _keepers:
        return
    try:
        _keepers[chain_id] = engine.raw_connection()
    except (SQLAlchemyError, OSError) as e:
        # An optimisation: failing to open it must never stop the node from starting.
        logger.warning("Could not open the keeper connection for chain %s: %s", chain_id, e)
        return
    logger.info("Holding a keeper connection for chain %s", chain_id)


def _release_keeper_connection(chain_id: str) -> None:
    """Close the chain's keeper connection, if one is held."""
    keeper = _keepers.pop(chain_id, None)
    if keeper is None:
        return
    try:
        keeper.close()
    except SQLAlchemyError as e:
        logger.warning("Could not close the keeper connection for chain %s: %s", chain_id, e)


class ChainDbMissingError(FileNotFoundError):
    """A resolved chain_id whose ``data/<id>/chain.db`` is absent and the
    caller did not opt into creation. Distinct from a generic
    FileNotFoundError so the app maps it to a clean 503 (comment 2775)
    while unrelated missing files keep their own behaviour."""


class ForeignChainDbError(PermissionError):
    """A resolved chain_id outside this process's declared chain set tried
    to open an existing ``data/<id>/chain.db`` — the "served but not
    followed" open that let a node read (and WAL-write sidecars into)
    another island's store with no guard (FOREIGN-CHAIN-DB-1, #673).

    The declared set is the opt-in: ``supported_chains`` (what this node
    follows/serves), ``bridge_supported_chains`` (what its bridge serves)
    and ``chain_id``, plus anything the process itself materialized via
    ``init_db``/``create_ok``. A caller that genuinely needs an unlisted
    store passes ``allow_foreign=True``; one-off ops tools can set
    ``AITBC_DB_ALLOW_FOREIGN_CHAINS=1``."""


class ChainDbCorruptError(RuntimeError):
    """Raised when ``PRAGMA quick_check`` detects SQLite corruption on ``chain.db`` (#1265).

    Startup (``init_db``) fails fast with this error so a node never boots onto
    a silently corrupted store; mid-run periodic sampling logs CRITICAL, sets
    ``chain_db_integrity_ok=0``, and quarantines the chain so block import,
    block proposal, and attestation signing refuse further writes/endorsements.
    """


# #1265: per-chain integrity quarantine and periodic sampling timestamps.
_corrupted_chains: dict[str, str] = {}
_corrupted_identities: dict[str, str] = {}
_last_integrity_check: dict[str, float] = {}
_last_checked_identity: dict[str, str] = {}
# Chains already noted as having no local store for integrity sampling.
# ``supported_chains`` may list islands produced elsewhere (#1960).
_absent_integrity_skip_noted: set[str] = set()


def _local_chain_db_file_exists(chain_id: str = "") -> bool:
    """True when this host has a materialized ``chain.db`` for ``chain_id``."""
    return Path(str(settings.get_db_path(_safe_chain_key(chain_id)))).is_file()


def _safe_chain_key(chain_id: str = "") -> str:
    if chain_id and chain_id.strip():
        return chain_id.strip()
    try:
        return resolve_chain_id(chain_id)
    # fall back to configured default chain
    except Exception as e:  # noqa: BLE001
        logger.debug("chain id resolution failed: %s", type(e).__name__)
        return settings.chain_id.strip() or "default"


# #1772: the quarantine dicts above are process-local, but the fleet runs
# aitbc-blockchain-node and aitbc-blockchain-rpc as separate processes (and
# the rpc unit itself runs --workers N). A chain.db quarantined in the node
# process for an unrecoverable WRITE error (READONLY / SQLITE_FULL — the
# file still passes PRAGMA quick_check) left every other process's /ready
# serving stale 200s. Persist the quarantine as a marker file beside
# chain.db so every process serving the same store sees it; the existing
# sweep + writability-probe confirm path (_confirm_quarantined_store_
# writable) clears it once the store accepts writes again.
QUARANTINE_MARKER_SUFFIX = ".quarantined"


def _quarantine_marker_path(chain_id: str = "") -> Path:
    """Marker file for ``chain_id``'s store: ``<chain.db>.quarantined``."""
    return Path(str(settings.get_db_path(_safe_chain_key(chain_id))) + QUARANTINE_MARKER_SUFFIX)


def _write_quarantine_marker(key: str, detail: str) -> None:
    """Record ``key``'s quarantine where sibling processes can see it."""
    path = _quarantine_marker_path(key)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
        tmp.write_text(f"{detail}\nrecorded={datetime.now(UTC).isoformat()} pid={os.getpid()}\n")
        os.replace(tmp, path)
    except OSError:
        # The in-process dict still quarantines this process; a missing
        # marker only narrows the blast radius back to #1740 behaviour.
        logger.warning("could not write chain.db quarantine marker %s", path, exc_info=True)


def _remove_quarantine_marker(key: str) -> None:
    try:
        _quarantine_marker_path(key).unlink(missing_ok=True)
    except OSError:
        logger.warning("could not remove chain.db quarantine marker for %s", key, exc_info=True)


def _remove_all_quarantine_markers() -> None:
    """Drop every marker under the data dir (clear-all path)."""
    try:
        from aitbc.constants import DATA_DIR

        for marker in (DATA_DIR / "data").glob(f"*/*{QUARANTINE_MARKER_SUFFIX}"):
            marker.unlink(missing_ok=True)
    except OSError:
        logger.warning("could not sweep chain.db quarantine markers", exc_info=True)


def _quarantine_marker_exists(key: str) -> bool:
    try:
        return _quarantine_marker_path(key).is_file()
    # unreadable marker path means not quarantined
    except Exception as e:  # noqa: BLE001
        logger.debug("quarantine marker probe failed: %s", type(e).__name__)
        return False


def _engine_is_memory(engine: Engine | None) -> bool:
    """True when ``engine`` is an in-memory store — markers are file-based
    and meaningless for ``:memory:`` (tests, dev)."""
    if engine is None:
        return False
    try:
        return engine.url.database == ":memory:"
    # unresolvable engine url means not memory
    except Exception as e:  # noqa: BLE001
        logger.debug("engine url probe failed: %s", type(e).__name__)
        return False


def _db_identity(key: str, engine: Engine | None = None, session: Session | None = None) -> str:
    target = engine
    if target is None and isinstance(session, Session):
        try:
            bind = session.get_bind()
            return f"{getattr(bind, 'url', '')}:{id(bind)}"
        # fall through to registry lookup
        except Exception as e:  # noqa: BLE001
            logger.debug("session bind probe failed: %s", type(e).__name__)
            target = None
    if target is None:
        target = _engines.get(key)
    if target is not None:
        return f"{target.url}:{id(target)}"
    return str(settings.get_db_path(key))


def is_chain_db_quarantined(chain_id: str = "") -> bool:
    """Whether ``chain_id``'s SQLite store is quarantined.

    #1772: true when THIS process recorded the quarantine OR a sibling
    process (the node unit, another rpc worker) left a marker file beside
    chain.db — split-unit deployments serve /ready from a process that
    never saw the write error itself.
    """
    key = _safe_chain_key(chain_id)
    return key in _corrupted_chains or _quarantine_marker_exists(key)


def chain_db_quarantine_reason(chain_id: str = "") -> str | None:
    """Return the recorded corruption reason for ``chain_id``, or None if healthy."""
    return _corrupted_chains.get(_safe_chain_key(chain_id))


def clear_chain_db_quarantine(chain_id: str = "") -> None:
    """Clear integrity quarantine and sampling state for ``chain_id`` (or all chains if empty)."""
    if not chain_id:
        _corrupted_chains.clear()
        _corrupted_identities.clear()
        _last_integrity_check.clear()
        _last_checked_identity.clear()
        _remove_all_quarantine_markers()
        return
    key = _safe_chain_key(chain_id)
    _corrupted_chains.pop(key, None)
    _corrupted_identities.pop(key, None)
    _last_integrity_check.pop(key, None)
    _last_checked_identity.pop(key, None)
    _remove_quarantine_marker(key)


# #1740: sqlite primary result codes that mean the store cannot accept
# writes until an operator intervenes — disk full, I/O errors, corruption,
# an unopenable/read-only/missing file. Transient contention (BUSY=5,
# LOCKED=6, ABORT=4) and data-level rejections (IntegrityError, constraint
# violations) are deliberately excluded: they resolve on their own or are
# handled by the caller's normal error path.
_UNRECOVERABLE_SQLITE_PRIMARY_CODES = frozenset({3, 8, 10, 11, 13, 14, 26})
# Fallback for drivers/wrappers that do not carry ``sqlite_errorcode``
# (SQLAlchemy keeps it on ``.orig``, and some errors arrive as plain
# strings). Matched case-insensitively against each exception's text.
_UNRECOVERABLE_DB_MESSAGE_NEEDLES: tuple[str, ...] = (
    "database or disk is full",  # SQLITE_FULL
    "disk i/o error",  # SQLITE_IOERR
    "database disk image is malformed",  # SQLITE_CORRUPT
    "file is not a database",  # SQLITE_NOTADB
    "unable to open database file",  # SQLITE_CANTOPEN
    "attempt to write a readonly database",  # SQLITE_READONLY
    "no space left on device",  # filesystem-level ENOSPC
)
_TRANSIENT_SQLITE_LOCK_PRIMARY_CODES = frozenset({5, 6})  # SQLITE_BUSY, SQLITE_LOCKED
_TRANSIENT_DB_LOCK_MESSAGE_NEEDLES: tuple[str, ...] = (
    "database is locked",
    "database table is locked",
    "database is busy",
)
_TRANSIENT_LOCK_CHECK_DETAIL = "integrity check could not run: transient database lock"


def _iter_db_exception_chain(exc: BaseException) -> Generator[BaseException]:
    """Yield ``exc`` plus its ``__cause__``/``__context__``/``.orig`` links."""
    seen: set[int] = set()
    stack: list[BaseException | None] = [exc]
    while stack:
        cur = stack.pop()
        if cur is None or id(cur) in seen:
            continue
        seen.add(id(cur))
        yield cur
        orig = getattr(cur, "orig", None)
        if isinstance(orig, BaseException):
            stack.append(orig)
        for link in (getattr(cur, "__cause__", None), getattr(cur, "__context__", None)):
            if isinstance(link, BaseException):
                stack.append(link)


def _classify_db_error_node(cur: BaseException) -> str | None:
    """Classify one exception node: sqlite primary code first, then message."""
    code = getattr(cur, "sqlite_errorcode", None)
    if isinstance(code, int):
        primary = code & 0xFF
        if primary in _UNRECOVERABLE_SQLITE_PRIMARY_CODES:
            name = getattr(cur, "sqlite_errorname", "") or f"sqlite_error_{primary}"
            return f"{type(cur).__name__} ({name}): {cur}"
    message = str(cur).lower()
    for needle in _UNRECOVERABLE_DB_MESSAGE_NEEDLES:
        if needle in message:
            return f"{type(cur).__name__}: {cur}"
    return None


def classify_unrecoverable_db_error(exc: BaseException | None) -> str | None:
    """Return a quarantine reason when ``exc`` is an unrecoverable store error (#1740).

    Walks the exception chain (``__cause__``/``__context__`` and SQLAlchemy's
    ``.orig``) looking for ``sqlite3`` error codes in
    ``_UNRECOVERABLE_SQLITE_PRIMARY_CODES`` — extended result codes are masked
    to their primary byte — then falls back to matching the driver's message
    text. Returns ``None`` for transient (locked/busy) and data-level
    (integrity/constraint) failures, which must NOT quarantine the chain.
    """
    if exc is None:
        return None
    for cur in _iter_db_exception_chain(exc):
        detail = _classify_db_error_node(cur)
        if detail is not None:
            return detail
    return None


def _is_transient_db_lock_error(exc: BaseException | None) -> bool:
    if exc is None:
        return False
    for cur in _iter_db_exception_chain(exc):
        code = getattr(cur, "sqlite_errorcode", None)
        if isinstance(code, int) and (code & 0xFF) in _TRANSIENT_SQLITE_LOCK_PRIMARY_CODES:
            return True
        message = str(cur).lower()
        if any(needle in message for needle in _TRANSIENT_DB_LOCK_MESSAGE_NEEDLES):
            return True
    return False


def quarantine_chain_db_for_error(
    chain_id: str = "",
    exc: BaseException | None = None,
    *,
    engine: Engine | None = None,
    session: Session | None = None,
    reason: str | None = None,
) -> str | None:
    """Quarantine ``chain_id``'s store when ``exc`` is unrecoverable (#1740).

    The #1265 integrity sweep only sees corruption that ``PRAGMA
    quick_check`` reports; SQLITE_FULL and its siblings leave the file
    structurally fine while every write fails, so the node used to retry
    imports forever while serving confident stale 200s. Recording the same
    quarantine here makes import/propose/attest refuse through the existing
    gates, and the sweep's write probe drives recovery once space returns.

    Returns the recorded reason, or ``None`` when ``exc`` is not
    quarantine-class (the caller then handles it normally).
    """
    detail = reason or classify_unrecoverable_db_error(exc)
    if detail is None:
        return None
    from .metrics import metrics_registry

    key = _safe_chain_key(chain_id)
    # Record the ENGINE identity, not the session's: session.get_bind() can
    # return a Connection mid-transaction, whose id would never match the
    # engine identity every other gate computes. When the bind is the Engine
    # itself the two strings are identical anyway.
    probe_engine = _probe_engine_for(key, engine, session)
    identity = _db_identity(key, engine=probe_engine)
    _corrupted_chains[key] = f"chain.db write failure — quarantined: {detail}"
    _corrupted_identities[key] = identity
    if not _engine_is_memory(probe_engine):
        _write_quarantine_marker(key, _corrupted_chains[key])
    metrics_registry.increment("chain_db_write_error_quarantines_total")
    metrics_registry.set_gauge("chain_db_integrity_ok", 0.0)
    logger.critical(
        "CRITICAL: unrecoverable chain.db error for chain %s — quarantining "
        "against block import, proposal, and attestation: %s",
        key,
        detail,
    )
    return _corrupted_chains[key]


def _probe_engine_for(key: str, engine: Engine | None, session: Session | None) -> Engine | None:
    """Resolve the Engine a writability probe should use for ``key``."""
    if engine is not None:
        return engine
    if isinstance(session, Session):
        try:
            bind = session.get_bind()
        # unbound session has no engine to probe
        except Exception as e:  # noqa: BLE001
            logger.debug("session bind probe failed: %s", type(e).__name__)
            bind = None
        candidate = bind if isinstance(bind, Engine) else getattr(bind, "engine", None)
        if isinstance(candidate, Engine):
            return candidate
    return _engines.get(key)


def _probe_chain_db_writable(engine: Engine | None) -> tuple[bool, str]:
    """#1740 writability probe: rewrite ``PRAGMA user_version`` to its current
    value — a real header write that needs journal and page space, so
    SQLITE_FULL surfaces even though ``PRAGMA quick_check`` passes on a
    full-but-unimpaired file. Returns ``(True, "ok")`` or ``(False, detail)``.
    """
    if engine is None:
        return (False, "no engine for write probe")
    try:
        with engine.begin() as conn:
            row = conn.execute(text("PRAGMA user_version")).first()
            current = int(row[0]) if row else 0
            conn.execute(text(f"PRAGMA user_version = {current}"))
    except (SQLAlchemyError, ValueError, TypeError) as exc:
        reason = classify_unrecoverable_db_error(exc)
        return (False, reason or f"{type(exc).__name__}: {exc}")
    return (True, "ok")


def _confirm_quarantined_store_writable(
    key: str,
    identity: str,
    engine: Engine | None,
    session: Session | None,
    detail: str,
) -> tuple[bool, str]:
    """#1740: ``PRAGMA quick_check`` cannot see "disk full" — a store that
    failed on SQLITE_FULL still passes it, so lifting the quarantine on
    quick_check alone would flap ready/unready every sweep. Require the
    writability probe to pass before clearing; on failure re-record the
    quarantine under the current identity.
    """
    from .metrics import metrics_registry

    probe_engine = _probe_engine_for(key, engine, session)
    probe_ok, probe_detail = _probe_chain_db_writable(probe_engine)
    if probe_ok:
        # Store accepts writes again — lift the quarantine everywhere,
        # including the shared marker sibling processes read (#1772).
        _remove_quarantine_marker(key)
        return (True, detail)
    reason = f"chain.db write probe failed — still quarantined: {probe_detail}"
    _corrupted_chains[key] = reason
    _corrupted_identities[key] = identity
    if not _engine_is_memory(probe_engine):
        _write_quarantine_marker(key, reason)
    metrics_registry.set_gauge("chain_db_integrity_ok", 0.0)
    metrics_registry.increment("chain_db_quarantined_rejections_total")
    return (False, reason)


def _record_integrity_verdict(
    key: str,
    identity: str,
    ok: bool,
    detail: str,
    *,
    raise_on_failure: bool,
    engine: Engine | None = None,
    session: Session | None = None,
) -> tuple[bool, str]:
    from .metrics import metrics_registry

    _last_integrity_check[key] = time.monotonic()
    _last_checked_identity[key] = identity
    metrics_registry.increment("chain_db_integrity_checks_total")
    if ok:
        _corrupted_chains.pop(key, None)
        _corrupted_identities.pop(key, None)
        metrics_registry.set_gauge("chain_db_integrity_ok", 1.0)
        return (True, "ok")
    _corrupted_chains[key] = detail
    _corrupted_identities[key] = identity
    # #1772: share the quarantine with sibling processes (node vs rpc
    # units, other rpc workers) via the marker file beside chain.db.
    # The ok path deliberately does NOT clear the marker: quick_check
    # passing says nothing about writability (SQLITE_FULL/READONLY leave
    # the file structurally fine), so only the writability-probe confirm
    # in ensure_chain_db_healthy may lift it.
    if not _engine_is_memory(_probe_engine_for(key, engine, session)):
        _write_quarantine_marker(key, detail)
    metrics_registry.increment("chain_db_integrity_failures_total")
    metrics_registry.set_gauge("chain_db_integrity_ok", 0.0)
    logger.critical(
        "CRITICAL: chain.db integrity check (PRAGMA quick_check) FAILED for chain %s: %s "
        "— quarantining chain against block import, proposal, and attestation",
        key,
        detail,
    )
    if raise_on_failure:
        raise ChainDbCorruptError(f"chain.db integrity check failed for {key}: {detail}")
    return (False, detail)


def _run_quick_check_rows(engine: Engine | None, session: Session | None) -> list[Any] | None:
    if engine is not None:
        with engine.connect() as conn:
            return list(conn.execute(text("PRAGMA quick_check")).fetchall())
    if isinstance(session, Session):
        return list(session.execute(text("PRAGMA quick_check")).fetchall())
    return None


def verify_chain_db_integrity(
    chain_id: str = "",
    *,
    engine: Engine | None = None,
    session: Session | None = None,
    raise_on_failure: bool = False,
) -> tuple[bool, str]:
    """Run ``PRAGMA quick_check`` on ``chain_id``'s SQLite store (#1265).

    Returns ``(True, "ok")`` when all pages pass, or ``(False, detail)`` when
    SQLite reports page/B-tree corruption or raises ``SQLAlchemyError``. Failed
    stores are marked quarantined in ``_corrupted_chains`` and optionally raise
    :class:`ChainDbCorruptError` (used by ``init_db`` for startup fail-fast).
    Transient locked/busy probe failures are unrunnable checks, not corruption
    verdicts: they write no quarantine marker.
    """
    key = _safe_chain_key(chain_id)
    target_engine = engine if engine is not None else (_engines.get(key) if session is None else None)
    identity = _db_identity(key, engine=target_engine, session=session)
    try:
        rows = _run_quick_check_rows(target_engine, session)
    # probe failure is recorded as a failed verdict unless it is transient contention
    except Exception as exc:  # noqa: BLE001
        if _is_transient_db_lock_error(exc):
            from .metrics import metrics_registry

            metrics_registry.increment("chain_db_integrity_check_unrunnable_total")
            detail = f"{_TRANSIENT_LOCK_CHECK_DETAIL} ({exc})"
            logger.warning("chain.db integrity check could not run for %s: transient database lock: %s", key, exc)
            return (False, detail)
        return _record_integrity_verdict(
            key, identity, False, str(exc), raise_on_failure=raise_on_failure, engine=target_engine, session=session
        )
    if rows is None:
        # No engine and no usable session — the check never ran. Returning ok
        # here would be a silent pass on an unverified store (#1954): fail
        # closed instead, without recording a corruption verdict.
        from .metrics import metrics_registry

        metrics_registry.increment("chain_db_integrity_check_unrunnable_total")
        logger.error("chain.db integrity check could not run for %s: no engine or session resolved", key)
        return (False, "integrity check could not run: no engine or session for chain store")
    verdicts = [str(r[0]).strip() for r in rows if r]
    if verdicts == ["ok"]:
        return _record_integrity_verdict(key, identity, True, "ok", raise_on_failure=False)
    detail = "; ".join(verdicts[:3]) if verdicts else "empty PRAGMA quick_check result"
    return _record_integrity_verdict(
        key, identity, False, detail, raise_on_failure=raise_on_failure, engine=target_engine, session=session
    )


def ensure_chain_db_healthy(
    chain_id: str = "",
    *,
    engine: Engine | None = None,
    session: Session | None = None,
    force: bool = False,
) -> tuple[bool, str]:
    """Gate consensus/apply write paths on ``chain.db`` integrity (#1265).

    - Returns ``(False, reason)`` immediately if ``chain_id`` is already
      quarantined on the same DB identity and the shared marker still exists
      (bumping ``chain_db_quarantined_rejections_total``).
    - A missing marker on a file-backed store makes a process-local quarantine
      stale: re-verify quick_check and the writability probe before clearing it.
    - Otherwise runs a periodic ``PRAGMA quick_check`` when ``force=True`` or
      at least ``settings.db_integrity_check_interval_seconds`` have elapsed
      since the last check on this store.
    """
    if not getattr(settings, "db_integrity_check_enabled", True):
        return (True, "disabled")
    from .metrics import metrics_registry

    key = _safe_chain_key(chain_id)
    target_engine = engine if engine is not None else (_engines.get(key) if session is None else None)
    if target_engine is None and session is None:
        if not _local_chain_db_file_exists(key):
            # Served-but-not-followed: rpc may route island chains with no
            # local store. Periodic sweeps must not ERROR every interval (#1960);
            # verify_chain_db_integrity still fails closed when called directly (#1954).
            if key not in _absent_integrity_skip_noted:
                _absent_integrity_skip_noted.add(key)
                logger.debug(
                    "chain.db integrity check skipped for %s: no local store on this host",
                    key,
                )
            return (True, "no_local_store")
        # Store exists but no cached engine — resolve it (#1960 regression path).
        try:
            target_engine = get_engine(key)
        except (ChainDbMissingError, ForeignChainDbError) as exc:
            metrics_registry.increment("chain_db_integrity_check_unrunnable_total")
            logger.error(
                "chain.db integrity check could not run for %s: local store not openable (%s)",
                key,
                exc,
            )
            return (False, f"integrity check could not run: {exc}")
    _absent_integrity_skip_noted.discard(key)
    identity = _db_identity(key, engine=target_engine, session=session)
    local_match = key in _corrupted_chains and _corrupted_identities.get(key) == identity
    marker_exists = _quarantine_marker_exists(key)
    probe_engine = _probe_engine_for(key, target_engine, session)
    marker_backed = not _engine_is_memory(probe_engine)
    if local_match and (marker_exists or not marker_backed) and not force:
        metrics_registry.increment("chain_db_quarantined_rejections_total")
        return (False, _corrupted_chains[key])
    interval = float(getattr(settings, "db_integrity_check_interval_seconds", 60.0))
    last = _last_integrity_check.get(key)
    same_identity = _last_checked_identity.get(key) == identity
    stale_process_local = local_match and marker_backed and not marker_exists
    due = (
        force
        or stale_process_local
        or not same_identity
        or last is None
        or (interval > 0 and (time.monotonic() - last) >= interval)
    )
    if not due:
        return (True, "ok")
    # #1772: a marker left by a sibling process (node unit quarantined,
    # this rpc worker unaware) must route through the writability-probe
    # confirm too — quick_check alone cannot lift a write-error quarantine.
    was_quarantined = key in _corrupted_chains or marker_exists
    ok, detail = verify_chain_db_integrity(key, engine=target_engine, session=session, raise_on_failure=False)
    if ok and was_quarantined:
        return _confirm_quarantined_store_writable(key, identity, target_engine, session, detail)
    if not ok and (was_quarantined or not detail.startswith(_TRANSIENT_LOCK_CHECK_DETAIL)):
        metrics_registry.increment("chain_db_quarantined_rejections_total")
    return (ok, detail)


def count_foreign_key_violations(engine: Engine) -> tuple[int, list[str]]:
    """#1615: run ``PRAGMA foreign_key_check`` and return ``(count, sample)``.

    Report-only: violations describe rows written while enforcement was off.
    Enabling ``foreign_keys`` does not retroactively fail them — it only
    refuses *new* violating writes — so a nonzero count here is a data
    finding for the operator, not a startup blocker.
    """
    with engine.connect() as conn:
        rows = conn.execute(text("PRAGMA foreign_key_check")).fetchall()
    sample = [" ".join(str(part) for part in row) for row in rows[:5]]
    return (len(rows), sample)


def maintain_chain_db_storage(chain_id: str = "") -> dict[str, int]:
    """#1616: per-sweep storage maintenance for one chain's store.

    Publishes ``chain_db_page_count`` / ``chain_db_freelist_pages`` gauges and
    runs a bounded ``PRAGMA incremental_vacuum`` of at most
    ``settings.db_incremental_vacuum_max_pages`` pages. On
    ``auto_vacuum=NONE`` databases (every store created before this change)
    the vacuum is a no-op and only the gauges do work; on
    ``auto_vacuum=INCREMENTAL`` stores it returns freed pages to the OS.
    Never raises for a missing store — the sweep logs and moves on.
    """
    from .metrics import metrics_registry

    key = _safe_chain_key(chain_id)
    engine = _engines.get(key)
    if engine is None:
        return {}
    stats: dict[str, int] = {}
    with engine.connect() as conn:
        page_count = int(conn.execute(text("PRAGMA page_count")).scalar() or 0)
        freelist = int(conn.execute(text("PRAGMA freelist_count")).scalar() or 0)
    stats["page_count"] = page_count
    stats["freelist_count"] = freelist
    metrics_registry.set_gauge("chain_db_page_count", float(page_count))
    metrics_registry.set_gauge("chain_db_freelist_pages", float(freelist))
    max_pages = int(getattr(settings, "db_incremental_vacuum_max_pages", 0) or 0)
    if max_pages > 0 and freelist > 0:
        budget = min(freelist, max_pages)
        with engine.connect() as conn:
            conn.execute(text(f"PRAGMA incremental_vacuum({budget})"))
            after = int(conn.execute(text("PRAGMA freelist_count")).scalar() or 0)
        freed = freelist - after
        if freed > 0:
            metrics_registry.increment("chain_db_incremental_vacuum_pages_total", float(freed))
            stats["freelist_after"] = after
            logger.info(
                "chain %s: incremental_vacuum freed %s pages (freelist %s -> %s)",
                key,
                freed,
                freelist,
                after,
            )
    return stats


# Chain ids this process materialized itself (init_db / create_ok callers)
# or explicitly opted into. Unioned with the settings-derived lists on
# every check, so tests that monkeypatch settings keep working and an
# operator-run genesis for a not-yet-configured chain registers it here.
_registered_chain_ids: set[str] = set()


def node_chain_ids() -> set[str]:
    """Chain ids this process declares: followed/served + bridge-served + own."""
    ids: set[str] = set()
    for raw in (
        getattr(settings, "supported_chains", "") or "",
        getattr(settings, "bridge_supported_chains", "") or "",
        getattr(settings, "chain_id", "") or "",
    ):
        ids.update(c.strip() for c in str(raw).split(",") if c.strip())
    return ids | _registered_chain_ids


def register_chain_db(chain_id: str) -> None:
    """Opt this process into opening ``chain_id``'s store.

    Called automatically by ``init_db``/``create_ok`` engine creation —
    whoever materializes a store may also open it. Other callers should
    prefer configuring the chain in supported/bridge_supported chains.
    """
    resolved = resolve_chain_id(chain_id)
    if resolved:
        _registered_chain_ids.add(resolved)


def _foreign_open_allowed(resolved_chain_id: str) -> bool:
    if os.environ.get("AITBC_DB_ALLOW_FOREIGN_CHAINS", "").strip().lower() in {"1", "true", "yes", "on"}:
        return True
    return resolved_chain_id in node_chain_ids()


def _encryption_enabled() -> bool:
    """Resolve whether SQLCipher is armed for this process.

    DB_ENCRYPTION_ENABLED=true with a missing/mistyped key path must not
    silently open a plaintext chain db — fail hard instead (#1069).
    """
    if not settings.db_encryption_enabled:
        return False
    if not settings.db_encryption_key_path.exists():
        raise RuntimeError(
            f"db_encryption_enabled is set but the key file does not exist: "
            f"{settings.db_encryption_key_path} — refusing to fall back to plaintext"
        )
    return True


def get_engine(chain_id: str = "", create_ok: bool = False, allow_foreign: bool = False) -> Engine:
    """Return the cached engine for ``chain_id``, creating it on first use.

    ``create_ok``: must be True to materialize a missing
    ``data/<chain_id>/chain.db`` (genesis/init/replay callers only). With
    the default False, a missing db file raises FileNotFoundError — the
    guard that keeps a stray chain_id or a computed path from silently
    creating 0-byte databases (NO-CREATE-DB-OPEN-1, #408). Creation is
    itself the opt-in for the chain: a materialized store registers the
    id for later opens.

    ``allow_foreign``: opening an *existing* store for a chain this
    process does not declare (not in supported/bridge_supported chains,
    not created here) raises ForeignChainDbError unless the caller opts
    in — serving/following lists are the normal declaration
    (FOREIGN-CHAIN-DB-1, #673).
    """
    resolved_chain_id = resolve_chain_id(chain_id)

    if resolved_chain_id not in _engines:
        db_path = settings.get_db_path(resolved_chain_id)

        from pathlib import Path as _Path

        if not _Path(db_path).is_file():
            if not create_ok:
                raise ChainDbMissingError(f"chain db missing: {db_path} (pass create_ok=True to create — genesis/init only)")
        elif not create_ok and not allow_foreign and not _foreign_open_allowed(resolved_chain_id):
            raise ForeignChainDbError(
                f"chain db for {resolved_chain_id} exists but the chain is not declared by this process "
                f"(supported_chains / bridge_supported_chains / chain_id / created here); pass allow_foreign=True "
                f"or set AITBC_DB_ALLOW_FOREIGN_CHAINS=1 for one-off tools"
            )

        if create_ok:
            _registered_chain_ids.add(resolved_chain_id)

        encryption_enabled = _encryption_enabled()

        if encryption_enabled:
            # Use SQLCipher with encryption key
            try:
                import sqlcipher3 as sqlite3
            except ImportError:
                raise RuntimeError(
                    "SQLCipher encryption enabled but sqlcipher3-binary not installed. Run: pip install sqlcipher3-binary"
                ) from None

            # Load encryption key from file (raw binary bytes, convert to hex)
            with open(settings.db_encryption_key_path, "rb") as f:
                key_bytes = f.read()
            key_hex = key_bytes.hex()

            # Create engine with SQLCipher (pooled per _sqlite_pool_kwargs).
            engine = create_engine(
                f"sqlite:///{db_path}",
                module=sqlite3,
                echo=False,
                **_sqlite_pool_kwargs(),
                connect_args={"check_same_thread": False, "timeout": 60.0},
            )

            # Set encryption key via connection event
            @event.listens_for(engine, "connect")
            def set_encryption_key(dbapi_connection: Any, connection_record: Any) -> None:
                dbapi_connection.execute(f"PRAGMA key = '{key_hex}'")
                _set_sqlite_pragmas(dbapi_connection, connection_record)
        else:
            # Use standard SQLite (pooled per _sqlite_pool_kwargs).
            # `timeout` must match the SQLCipher branch and the legacy
            # `_engine` below (60s): without it sqlite3's 5s default applies
            # while `_set_sqlite_pragmas` still installs busy_timeout=60000 —
            # the common unencrypted path failed locked-wait far earlier than
            # the configured budget (#1558).
            engine = create_engine(
                f"sqlite:///{db_path}",
                echo=False,
                **_sqlite_pool_kwargs(),
                connect_args={"check_same_thread": False, "timeout": 60.0},
            )

            @event.listens_for(engine, "connect")
            def _on_chain_engine_connect(dbapi_connection: Any, connection_record: Any) -> None:
                _set_sqlite_pragmas(dbapi_connection, connection_record)

        _engines[resolved_chain_id] = engine

    return _engines[resolved_chain_id]


def _sqlite_pool_kwargs() -> dict[str, Any]:
    """Pool arguments for chain SQLite engines (#3828 MEM-RPC-SQLITE-POOL-1).

    NullPool opened a fresh connection per session, each with its own SQLite
    page cache — under the RPC's wide threadpool that multiplied anonymous
    RSS. QueuePool bounds concurrent connections so page caches are shared
    and reused. ``db_sqlite_pool_size <= 0`` restores NullPool semantics.
    """
    if settings.db_sqlite_pool_size <= 0:
        return {"poolclass": NullPool}
    return {
        "poolclass": QueuePool,
        "pool_size": settings.db_sqlite_pool_size,
        "max_overflow": settings.db_sqlite_pool_max_overflow,
        "pool_timeout": 30,
    }


def _set_sqlite_pragmas(dbapi_connection: Any, connection_record: Any) -> None:
    """Set WAL and tuning pragmas on every new SQLite connection."""
    cursor = dbapi_connection.cursor()
    # #1616 CHAINDB-VACUUM-1: databases created after this change get
    # auto_vacuum=INCREMENTAL because this pragma lands on the first
    # connection, before create_all builds the tables. It MUST run before
    # journal_mode=WAL: once a database is in WAL mode the auto_vacuum
    # header change is refused (verified: WAL-first leaves auto_vacuum=0 on
    # a fresh file). On an existing database the pragma is a silent no-op —
    # the header only changes via a full VACUUM — so ordering is safe on
    # every connect.
    cursor.execute("PRAGMA auto_vacuum=INCREMENTAL")
    cursor.execute("PRAGMA journal_mode=WAL")
    cursor.execute("PRAGMA synchronous=NORMAL")
    # #3867 MEM-SQLITE-CACHESIZE-1: the page cache is per-connection, so it is
    # bounded by db_sqlite_cache_size_kib (default ~8 MiB) rather than the old
    # hardcoded -64000 (~64 MiB). With the #3828 pool a full 30-connection
    # engine now commits ~240 MiB of cache instead of ~1.9 GiB, and the bound
    # holds per chain engine. A smaller cache only costs extra disk reads
    # under heavy scans — WAL/checkpoint semantics are unaffected.
    cursor.execute(f"PRAGMA cache_size=-{settings.db_sqlite_cache_size_kib}")
    # temp_store=MEMORY keeps ORDER BY/GROUP BY temp b-trees off disk. Temp
    # pages are not counted in cache_size and are transient per statement,
    # so the RAM cost tracks sort working-set size rather than the pool; kept
    # deliberately — the hot RPC read paths rely on it.
    cursor.execute("PRAGMA temp_store=MEMORY")
    cursor.execute("PRAGMA mmap_size=30000000000")
    cursor.execute("PRAGMA busy_timeout=60000")
    # #1615 CHAINDB-FK-ENFORCE-1: foreign_keys is per-connection and defaults
    # OFF; opt-in only — see settings.db_foreign_keys_enabled for why the
    # default stays off.
    if settings.db_foreign_keys_enabled:
        cursor.execute("PRAGMA foreign_keys=ON")
    cursor.close()


# Standard SQLite with file-based encryption via file permissions
_db_path = settings.db_path
_engine = create_engine(
    f"sqlite:///{settings.db_path}",
    echo=False,
    **_sqlite_pool_kwargs(),
    connect_args={"check_same_thread": False, "timeout": 60.0},
)


@event.listens_for(_engine, "connect")
def _on_engine_connect(dbapi_connection: Any, connection_record: Any) -> None:
    _set_sqlite_pragmas(dbapi_connection, connection_record)


# --- #1314 R1: identity-map invalidation after raw-SQL writes (v24-gated) ---
#
# Raw ``session.execute(text("UPDATE account ..."))`` writes bypass the ORM
# identity map: objects already loaded in the session keep stale attribute
# values, so a later ``session.get``/attribute read returns pre-write state.
# ``ParitySession.execute`` detects writes to mapped tables and expires the
# matching identity-map instances — but ONLY while the v24 rules context is
# active (set by ``apply_transaction_guarded`` for block_version >= 24). With
# the flag off the session behaves exactly like a plain ``Session``, keeping
# the primitive inert until STATE_TRANSITION_V24_HEIGHT is pinned.


_DML_WRITE_RE = re.compile(
    r"^\s*(?:/\*.*?\*/\s*)*(?:UPDATE|INSERT\s+INTO|DELETE\s+FROM)\s+[`\"'\[]?(\w+)",
    re.IGNORECASE | re.DOTALL,
)


def _written_table_names(statement: Any) -> set[str]:
    """Best-effort extraction of table names written by a statement."""
    if isinstance(statement, (Insert, Update, Delete)):
        table = getattr(statement, "table", None)
        name = getattr(table, "name", None)
        return {name} if name else set()
    try:
        text_form = str(statement)
    # unstringifiable statement writes nothing we can match
    except Exception as e:  # noqa: BLE001
        logger.debug("statement stringify failed: %s", type(e).__name__)
        return set()
    match = _DML_WRITE_RE.match(text_form)
    return {match.group(1)} if match else set()


class ParitySession(Session):
    """Session that expires identity-map objects after raw-SQL writes (v24 only).

    When ``_v24_rules_active`` is set, any ``execute()`` of an
    UPDATE/INSERT/DELETE against a mapped table expires every loaded instance
    of the corresponding mapped class in this session's identity map, so the
    next read reloads committed state instead of serving stale attributes.
    Outside the v24 context this is a no-op — byte-identical behavior to a
    plain ``Session``.
    """

    def _expire_written_tables(self, tables: set[str]) -> None:
        if not tables or not v24_rules_is_active():
            return
        normalized = {t.rsplit(".", 1)[-1].strip("`\"'[]") for t in tables}
        # E c23626 item 1: expire() on a dirty instance silently DISCARDS its
        # pending (unflushed) attribute changes — under autoflush=False that
        # would lose an ORM mutation the raw write was never meant to erase.
        # Pre-v24 semantics keep the pending change; expire only clean
        # instances so stale reads are still refreshed.
        #
        # Q7 (#1314): the original loop expired EVERY clean instance of the
        # table on every raw write -- O(identity map) expire() calls per tx
        # (measured 8.6 ms/tx at 2000 pinned accounts). An instance that is
        # already fully expired reloads on its next read anyway, so re-expiring
        # it is a no-op; only the few instances reloaded since the previous
        # write need expiring. Same observable semantics, O(reloaded) expires.
        dirty_states = {id(st) for st in self.identity_map._dirty_states()}  # noqa: SLF001
        for state in list(self.identity_map.all_states()):
            if state.expired or id(state) in dirty_states:
                continue
            table = getattr(state.class_, "__table__", None)
            if table is not None and table.name in normalized:
                obj = state.obj()
                if obj is not None:
                    self.expire(obj)

    def execute(self, statement: Any, *args: Any, **kwargs: Any) -> Any:
        result = super().execute(statement, *args, **kwargs)
        tables = _written_table_names(statement)
        if tables:
            self._expire_written_tables(tables)
        return result


# Production session configuration — the single source of truth for how
# consensus-relevant sessions must behave. autoflush=False + expire_on_commit=False
# are load-bearing: raw-SQL writes and identity-map staleness semantics differ
# under any other configuration, and tests that diverge from this prove nothing
# about production behavior (#1314; golden engine and tests/conftest.py previously
# diverged — see ADQ-1109-16).
PROD_SESSION_KWARGS: dict[str, Any] = {
    "autoflush": False,
    "autocommit": False,
    "class_": ParitySession,
    "expire_on_commit": False,
}


def prod_parity_sessionmaker(bind: Any = None) -> sessionmaker:
    """Return a sessionmaker configured identically to production sessions.

    Tests and tooling that exercise apply/state-transition paths must use this
    (or ``session_scope``) — a plain ``Session(engine)`` or ``sessionmaker``
    with default kwargs silently diverges from production semantics.
    """
    return sessionmaker(bind=bind, **PROD_SESSION_KWARGS)


# Session factory for the module-level engine (sessionmaker factory pattern).
_session_factory = sessionmaker(bind=_engine, **PROD_SESSION_KWARGS)

# Cache of session factories per chain_id (chain-specific engines are created
# lazily by get_engine; reuse a sessionmaker once the engine exists).
_session_factories: dict[str, sessionmaker] = {}


def _get_session_factory(chain_id: str, create_ok: bool = False, allow_foreign: bool = False) -> sessionmaker:
    """Get (or create and cache) a sessionmaker bound to the chain's engine."""
    resolved_chain_id = resolve_chain_id(chain_id)
    if resolved_chain_id not in _session_factories:
        engine = get_engine(chain_id, create_ok=create_ok, allow_foreign=allow_foreign)
        _session_factories[resolved_chain_id] = prod_parity_sessionmaker(bind=engine)
    return _session_factories[resolved_chain_id]


# Secure session scope with validation
@contextmanager
def _secure_session_scope() -> Generator[Session]:
    """Internal secure session scope with validation"""
    with _session_factory() as session:
        yield session


# Public session scope wrapper with validation
@contextmanager
def session_scope(chain_id: str = "", create_ok: bool = False, allow_foreign: bool = False) -> Generator[Session]:
    """Public session scope with application-layer validation

    Args:
        chain_id: Chain ID to use for database connection. If empty, uses default chain.
        create_ok: opt into materializing a missing chain.db (genesis/init only, #408).
        allow_foreign: opt into opening a store for a chain this process does not
            declare — refused by default (FOREIGN-CHAIN-DB-1, #673).
    """
    factory = _get_session_factory(chain_id, create_ok=create_ok, allow_foreign=allow_foreign)
    with factory() as session:
        yield session


# Internal engine reference (not exposed)
_engine_internal = _engine


def _is_valid_sql_identifier(name: str) -> bool:
    """Validate that a string is a safe SQL identifier (table/column name).

    Kept alongside the dialect quoting in `_migrate_existing_columns` rather than replaced by
    it: this rejects a name outright, quoting merely makes one safe to interpolate. Note what
    it does *not* tell you -- `transaction` passes, and `transaction` is a SQLite keyword.
    """
    if not name or len(name) > 128:
        return False
    return name.replace("_", "").isalnum() and name[0].isalpha()


def _default_clause(column: Column[Any], engine: Engine) -> str:
    """Render a column's model-side default as a SQL DEFAULT clause, or "" if it cannot be.

    Both halves of this used to be done by string formatting, and both were wrong:

    * A callable default -- `Field(default_factory=lambda: datetime.now(UTC))` -- arrived here
      as the function object and got interpolated by `repr`, producing
      `DEFAULT <function Account.<lambda> at 0x7f...>`. 24 columns in this schema have one,
      every `created_at` / `updated_at` / `timestamp` on every core table, and all 24 are
      NOT NULL, so the ALTER could not have been skipped either. It is evaluated once here
      and the result becomes a constant, which is what a hand-written backfill would do.
    * A literal was rendered by `isinstance(val, str)` and an f-string. The dialect knows how
      to write a literal of any type it supports, including the quoting, so it does it.

    Returns "" when the dialect cannot render the value, so the caller emits an ALTER with no
    DEFAULT -- which succeeds for a nullable column and fails loudly for one that is not,
    rather than writing something that parses into the wrong value (V23-77).
    """
    default = column.default
    # `Column.default` is a `DefaultGenerator`; only the `ColumnDefault` branch of that carries
    # a value at all. A server-side or sequence default is not something to re-render here.
    if not isinstance(default, ColumnDefault) or default.arg is None:
        return ""
    try:
        # SQLAlchemy wraps a zero-argument `default_factory` in a callable that takes an
        # execution context and ignores it. There is no context at DDL time, so it gets None --
        # and a default that genuinely reads the context cannot be reduced to a constant
        # anyway, so it fails here and is reported as one this cannot render.
        value = default.arg(None) if default.is_callable else default.arg  # type: ignore[arg-type]
        rendered = literal(value, column.type).compile(engine, compile_kwargs={"literal_binds": True})
    # evaluating or compiling failed: we cannot express this
    except Exception:  # noqa: BLE001
        logger.warning(
            "Cannot render a DEFAULT for %s.%s; adding the column without one",
            column.table.name,
            column.name,
        )
        return ""
    return f" DEFAULT {rendered}"


def _add_missing_column(conn, engine: Engine, table_name: str, col, quote) -> None:
    """Add one missing column to an existing table, tolerating a lost startup race.

    Extracted from `_migrate_existing_columns` (c901); the behavior contract is
    unchanged, comments included.
    """
    coltype = col.type.compile(engine.dialect)
    default = _default_clause(col, engine)
    if not default and not col.nullable:
        # This used to emit `DEFAULT ''` and carry on, on a comment about text
        # columns. 91 columns in this schema are NOT NULL with no model default,
        # and they are the ones that matter: `block.height INTEGER DEFAULT ''`,
        # `escrow.amount INTEGER DEFAULT ''`, `transaction.payload JSON DEFAULT ''`,
        # `governance_proposal.voting_ends DATETIME DEFAULT ''`. That does not fail
        # -- it writes a schema whose default is nonsense for the type, and the
        # first insert that omits the column stores it.
        #
        # A NOT NULL column with no default genuinely cannot be back-filled into a
        # table that has rows; SQLite rejects it too. So say which column, and stop.
        # Unreachable for a table `create_all` built, since it builds the column.
        raise RuntimeError(
            f"{table_name}.{col.name} is NOT NULL with no default that can be "
            f"rendered as SQL, so it cannot be added to a table that already has "
            f"rows. It needs a migration under migrations/, not this."
        )
    try:
        conn.execute(text(f"ALTER TABLE {quote(table_name)} ADD COLUMN {quote(col.name)} {coltype}{default}"))
    except OperationalError as exc:
        # #5073: node and rpc start together and both run this migration against
        # the same chain.db. Both inspect the pre-migration schema, both decide
        # the column is missing, both ALTER -- and the loser hits
        # "duplicate column name" here even though nothing is wrong. That used
        # to crash the service on start. A duplicate column is proof the other
        # process won the race, so verify what landed and continue -- but verify
        # against a FRESH connection, not this transaction's possibly-stale
        # snapshot, and compare the type: a present column whose type is not what
        # this migration would have written is a corrupt schema, not a lost race,
        # and startup must still fail loudly rather than boot onto it.
        if "duplicate column" not in str(exc).lower():
            raise
        with engine.connect() as fresh:
            row = fresh.execute(
                text("SELECT type FROM pragma_table_info(:tbl) WHERE name = :col"),
                {"tbl": table_name, "col": col.name},
            ).fetchone()
        landed = (row[0] or "").strip().upper() if row else ""
        wanted = coltype.strip().upper()
        if not row or landed != wanted:
            raise RuntimeError(
                f"{table_name}.{col.name} already exists with type {landed or '<missing>'}, "
                f"not the {wanted} this migration would add — the schema disagrees with "
                f"the model and this is not a startup race. It needs a migration under "
                f"migrations/, not this."
            ) from exc


def _migrate_existing_columns(engine: Engine) -> None:
    """Add missing columns to existing SQLite tables.

    `chain_metadata.create_all` only creates new tables — it does not add
    columns to tables that already exist. This function inspects each table
    in the metadata and adds any columns that are missing from the DB schema.

    Identifiers go through the dialect's quoter. They used to be interpolated bare, which
    made this a startup crash rather than a migration on any chain database old enough to
    be missing a column on `transaction`: that is a reserved word in SQLite, so
    `ALTER TABLE transaction ADD COLUMN nonce INTEGER DEFAULT 0` is a syntax error. It is
    the only identifier of the 164 in this schema that needs quoting, and it names the
    chain's central table — the one most likely to gain a column (V23-77).

    It reconciles columns and nothing else: a table that exists keeps whatever indexes and
    constraints it has, so an old database ends up with the current columns and its original
    index set. Alembic under `migrations/` is what covers the rest.
    """
    inspector = inspect(engine)
    quote = engine.dialect.identifier_preparer.quote
    with engine.begin() as conn:
        for table_obj in chain_metadata.sorted_tables:
            table_name = table_obj.name
            if not _is_valid_sql_identifier(table_name):
                continue
            if not inspector.has_table(table_name):
                continue
            existing_cols = {col["name"] for col in inspector.get_columns(table_name)}
            for col in table_obj.columns:
                if col.name in existing_cols:
                    continue
                if not _is_valid_sql_identifier(col.name):
                    continue
                _add_missing_column(conn, engine, table_name, col, quote)


def _bond_escrow_address() -> str:
    """Return the canonical bond escrow address."""
    env = os.getenv("BOND_ESCROW_ADDRESS", "")
    if env:
        return canonical_address(env)
    from eth_utils import keccak

    return canonical_address("0x" + keccak(b"aitbc.bond.escrow").hex()[:40])


def _bond_burn_address() -> str:
    """Return the canonical bond burn address."""
    env = os.getenv("BOND_BURN_ADDRESS", "")
    if env:
        return canonical_address(env)
    from eth_utils import keccak

    return canonical_address("0x" + keccak(b"aitbc.bond.burn").hex()[:40])


def ensure_bond_accounts(session: Session, chain_id: str) -> list[str]:
    """Create zero-balance bond escrow and burn accounts on an EMPTY chain only (#1814).

    The state root hashes every account row, zero-balance ones included, so a row
    inserted here after genesis changes the accounts hash without any block carrying
    it. On a chain that already has blocks the rows are part of the genesis
    allocations; a missing one means this node's ``BOND_ESCROW_ADDRESS`` /
    ``BOND_BURN_ADDRESS`` names an address the chain never had. Inserting it would
    silently diverge the node from its own head and wedge it on the next import, so
    it is reported loudly instead (``startup_bond_account_missing_total``) and left
    alone. The missing addresses are returned so ``init_db`` can refuse to start.
    """

    from .metrics import metrics_registry

    missing: list[str] = []
    has_blocks = session.exec(select(Block.height).where(Block.chain_id == chain_id).limit(1)).first() is not None
    for address in (_bond_escrow_address(), _bond_burn_address()):
        ait_addr = _to_ait_address(address)
        if session.get(Account, (chain_id, ait_addr)):
            continue
        if has_blocks:
            metrics_registry.increment("startup_bond_account_missing_total")
            logger.error(
                "Bond account %s is not in chain %s's state but the chain already has blocks: the "
                "BOND_ESCROW_ADDRESS/BOND_BURN_ADDRESS environment disagrees with the chain. Not creating "
                "it (it would diverge the state root from the head); fix the environment.",
                ait_addr,
                chain_id,
            )
            missing.append(ait_addr)
            continue
        session.add(Account(chain_id=chain_id, address=ait_addr, balance=0, nonce=0, updated_at=datetime.now(UTC)))
        logger.info("Created bond account %s for chain %s", ait_addr, chain_id)
    session.commit()
    return missing


_AUTHORITY_PARAMETERS = ("governance_executors", "escrow_settlement_authority", "bond_slash_authority")

# (chain_id, parameter) pairs already warned about in this process. init_db
# runs on every chain DB open, which on a multi-island node repeats the same
# advisory tens of times a day; the warning is still emitted at the same
# level, just only on the first sighting of each unset parameter.
_authority_warning_emitted: set[tuple[str, str]] = set()


def _warn_unset_authority_parameters(session: Session, chain_id: str) -> None:
    """Report authority chain parameters that are unset on this chain.

    Below state-transition v5 an unset ``governance_executors`` takes the
    lenient branch — any funded sender may execute governance — and the
    settlement/slash authorities are lenient below their gate heights the
    same way. These parameters are consensus state: every node must hold
    identical values or validation diverges silently (the state root only
    covers accounts), and a value written before replay would apply to
    blocks mined before it was legitimately set. They can therefore only
    ever be set through chain history — genesis, or a GOVERNANCE_EXECUTE —
    never from a node's startup code or its environment. init reports the
    gap so an operator sees it; it does not write. Each (chain, parameter)
    warns once per process — repeats add no information.
    """
    for parameter in _AUTHORITY_PARAMETERS:
        if (chain_id, parameter) in _authority_warning_emitted:
            continue
        row = session.exec(
            select(ChainParameter).where(
                ChainParameter.chain_id == chain_id,
                ChainParameter.parameter == parameter,
            )
        ).first()
        if row and row.value.strip():
            continue
        _authority_warning_emitted.add((chain_id, parameter))
        logger.warning(
            "chain %s: authority parameter %s is not set; below its gate height the lenient "
            "branch applies — set it through genesis or governance, not env",
            chain_id,
            parameter,
        )


def _collect_latest_parameter_changes(session: Session, chain_id: str) -> tuple[dict[str, tuple[int, str, str | None]], bool]:
    """Replay sealed GOVERNANCE_EXECUTEs into parameter history.

    Returns ``(latest, had_executes)`` where ``latest`` maps parameter to
    ``(block_height, value, proposal_id)`` of its newest recorded change.
    """
    executes = session.exec(
        select(Transaction)
        .where(
            Transaction.chain_id == chain_id,
            Transaction.type == "GOVERNANCE_EXECUTE",
            Transaction.block_height.isnot(None),  # type: ignore[union-attr]
        )
        .order_by("block_height", "id")
    ).all()
    latest: dict[str, tuple[int, str, str | None]] = {}
    for execute_tx in executes:
        payload: Any = execute_tx.payload or {}
        if isinstance(payload, str):
            try:
                payload = json.loads(payload)
            except ValueError:
                continue
        execution_payload = payload.get("execution_payload", {}) or {}
        if execution_payload.get("action", "parameter_change") != "parameter_change":
            continue
        parameter = execution_payload.get("parameter")
        if not parameter or execute_tx.block_height is None:
            continue
        raw_value = execution_payload.get("value")
        # ``value: null`` is a deliberate clear ("") — str(None) would write
        # the literal "None", which resolvers treat as a real address string.
        value = "" if raw_value is None else str(raw_value)
        record_chain_parameter_history(
            session, chain_id, parameter, value, payload.get("proposal_id"), execute_tx.block_height, overwrite=True
        )
        latest[parameter] = (execute_tx.block_height, value, payload.get("proposal_id"))
    return latest, bool(executes)


def _fill_missing_current_params(
    session: Session,
    chain_id: str,
    latest: dict[str, tuple[int, str, str | None]],
    existing_params: set[Any],
) -> bool:
    """Fill current rows that are missing entirely (e.g. after import-chain
    wiped the table): the latest recorded change is the value in force."""
    changed = False
    for parameter, (height, value, proposal_id) in latest.items():
        if parameter in existing_params:
            continue
        session.add(
            ChainParameter(
                chain_id=chain_id,
                parameter=parameter,
                value=value,
                proposal_id=proposal_id,
                applied_height=height,
            )
        )
        changed = True
        logger.info(
            "Restored chain parameter %s=%s on %s from sealed execute at height %s", parameter, value, chain_id, height
        )
    return changed


def _resolve_applied_height(session: Session, chain_id: str, row: ChainParameter, latest: dict[str, Any]) -> int | None:
    if row.parameter in latest:
        return int(latest[row.parameter][0])
    if row.proposal_id:
        # No recorded parameter_change — fall back to the proposal's
        # execution tx height (e.g. a row whose execute predates the
        # execution_payload shape).
        proposal = session.exec(
            select(GovernanceProposal).where(
                GovernanceProposal.chain_id == chain_id,
                GovernanceProposal.proposal_id == row.proposal_id,
            )
        ).first()
        tx_hash = proposal.execution_tx_hash if proposal else None
        if tx_hash:
            exec_tx = session.exec(
                select(Transaction).where(
                    Transaction.chain_id == chain_id,
                    Transaction.tx_hash == tx_hash,
                )
            ).first()
            if exec_tx and exec_tx.block_height is not None:
                return int(exec_tx.block_height)
    return None


def _backfill_applied_heights(session: Session, chain_id: str, latest: dict[str, tuple[int, str, str | None]]) -> bool:
    rows = session.exec(
        select(ChainParameter).where(
            ChainParameter.chain_id == chain_id,
            ChainParameter.applied_height.is_(None),  # type: ignore[union-attr]
        )
    ).all()
    changed = False
    for row in rows:
        applied_h = _resolve_applied_height(session, chain_id, row, latest)
        if applied_h is None:
            continue
        row.applied_height = applied_h
        session.add(row)
        record_chain_parameter_history(session, chain_id, row.parameter, row.value, row.proposal_id, applied_h)
        changed = True
        logger.info(
            "Backfilled applied_height=%s for chain parameter %s on %s",
            applied_h,
            row.parameter,
            chain_id,
        )
    return changed


def _rebuild_chain_parameters(session: Session, chain_id: str) -> bool:
    """Replay sealed GOVERNANCE_EXECUTEs into parameter history + current rows.

    Shared by init-time backfill and the import-chain wipe/rebuild. Executes
    order by ``(block_height, id)`` — insertion order equals apply order on
    every node (each block's transactions are written in block order whether
    applied live or bulk-imported), so two same-height executes on one
    parameter resolve to the same last-write-wins value everywhere. ``id``
    also makes the rebuild identical to what live apply recorded.

    Current rows are only filled when missing — an existing row may
    legitimately lead history (a fresh upsert or a newer unexecuted change)
    and is never clobbered at startup. No commit: the caller owns the
    transaction boundary (init commits at the end; import commits once for
    wipe+import+rebuild).

    Returns True when anything was written or replayed.
    """
    latest, had_executes = _collect_latest_parameter_changes(session, chain_id)

    # autoflush is off on these sessions — flush so the dedupe check in
    # record_chain_parameter_history sees the rows just added above.
    session.flush()
    changed = had_executes

    existing_params = set(session.exec(select(ChainParameter.parameter).where(ChainParameter.chain_id == chain_id)).all())
    if _fill_missing_current_params(session, chain_id, latest, existing_params):
        changed = True
    session.flush()

    if _backfill_applied_heights(session, chain_id, latest):
        changed = True
    return changed


def _backfill_param_heights(session: Session, chain_id: str) -> None:
    """Rebuild ``chain_parameter_history`` and ``applied_height`` from sealed history.

    Every parameter change is a sealed GOVERNANCE_EXECUTE whose payload carries
    ``execution_payload.parameter_change`` — the full version list is already
    in chain history, so rebuilding it locally is consensus-safe (unlike the
    parameter values, which must only ever come from replay/upserts). Rows
    without a resolvable change (e.g. operator-seeded dormant chains) keep
    NULL ``applied_height``, which resolvers treat as "set at an unknown
    height" — the pre-tracking status quo.
    """
    if _rebuild_chain_parameters(session, chain_id):
        session.commit()


def init_db(chain_id: str = "") -> None:
    """Initialize database with file-based encryption

    Args:
        chain_id: Chain ID to initialize. If empty, uses default chain.
    """
    resolved_chain_id = resolve_chain_id(chain_id)
    db_path = settings.get_db_path(resolved_chain_id)

    # Create database directory with chain_id subdirectory
    db_path.parent.mkdir(parents=True, exist_ok=True)

    # Get or create chain-specific engine. init_db materializes the store, so
    # the chain is registered as this process's own — later opens of it are
    # never "foreign" (genesis for a not-yet-configured chain id included).
    engine = get_engine(resolved_chain_id, create_ok=True)
    if getattr(settings, "db_integrity_check_enabled", True):
        verify_chain_db_integrity(resolved_chain_id, engine=engine, raise_on_failure=True)
    if getattr(settings, "db_foreign_keys_enabled", False):
        # #1615: report pre-existing FK violations once at startup. Report-only —
        # enforcement refuses new bad writes; it does not retroactively fail
        # rows written while foreign_keys was off.
        fk_count, fk_sample = count_foreign_key_violations(engine)
        if fk_count:
            logger.warning(
                "chain %s: %s foreign key violation(s) under PRAGMA foreign_key_check "
                "(first: %s) — enforcement is on for new writes",
                resolved_chain_id,
                fk_count,
                "; ".join(fk_sample),
            )
        else:
            logger.info("chain %s: foreign_key_check clean", resolved_chain_id)
    _hold_keeper_connection(resolved_chain_id, engine)

    # No try/except here. This used to swallow anything whose message contained "already
    # exists", on the reasoning that existing tables are fine -- but `create_all` defaults to
    # `checkfirst=True` and skips what is already there, so it does not raise for that reason.
    # What it did raise for, until V23-74, was a duplicate `CREATE INDEX`: every service shared
    # one global `MetaData` and `extend_existing` appended index objects a table already had.
    # `aitbc_chain` owns its tables now, that cause is gone, and matching on an exception's
    # *message* was never a safe way to tell a benign collision from a corrupt schema anyway
    # -- the wording belongs to SQLAlchemy and the driver, not to us. Anything raised here is
    # a real problem with this node's database and should stop it starting (V23-77).
    chain_metadata.create_all(engine)

    # Add missing columns to existing tables (create_all only creates new tables)
    _migrate_existing_columns(engine)

    # Ensure bond escrow and burn accounts exist for this chain.
    with session_scope(resolved_chain_id) as session:
        missing_bond = ensure_bond_accounts(session, resolved_chain_id)
        if missing_bond and settings.startup_account_check_strict:
            raise RuntimeError(
                f"chain {resolved_chain_id} has blocks but lacks bond account(s) {', '.join(missing_bond)}: "
                "BOND_ESCROW_ADDRESS/BOND_BURN_ADDRESS disagree with the chain. Refusing to start "
                "(startup_account_check_strict); set them to the chain's addresses (or unset them)."
            )
        _backfill_param_heights(session, resolved_chain_id)
        _warn_unset_authority_parameters(session, resolved_chain_id)


def shutdown_db(chain_id: str = "") -> None:
    """Shutdown database connection and encrypt if needed.

    Args:
        chain_id: Chain ID to shutdown. If empty, uses default chain.
    """
    resolved_chain_id = resolve_chain_id(chain_id)

    # Check if we need to encrypt the database back
    if resolved_chain_id in _db_temp_paths:
        temp_path = _db_temp_paths[resolved_chain_id]
        db_path = settings.get_db_path(resolved_chain_id)

        # Same gate as get_engine: flag plus key file, no chain-id literal.
        encryption_enabled = settings.db_encryption_enabled and settings.db_encryption_key_path.exists()

        if encryption_enabled and isinstance(temp_path, os.PathLike) and os.path.exists(temp_path):
            # Encrypt the temporary file back to the original location
            key = get_encryption_key(settings.db_encryption_key_path)
            if key is None:
                raise RuntimeError(f"Database encryption enabled but key not found at {settings.db_encryption_key_path}")

            try:
                encrypt_database(Path(temp_path), key)
                # Move encrypted file to original location
                encrypted_path = Path(temp_path).with_suffix(".db.encrypted")
                encrypted_path.replace(db_path)
                # Clean up temporary file
                Path(temp_path).unlink(missing_ok=True)
                del _db_temp_paths[resolved_chain_id]
            except (OSError, ValueError, TypeError) as e:
                raise RuntimeError(f"Failed to encrypt database for chain {resolved_chain_id}: {e}") from e

    # Dispose of engine and cached session factory
    _release_keeper_connection(resolved_chain_id)
    clear_chain_db_quarantine(resolved_chain_id)
    _session_factories.pop(resolved_chain_id, None)
    if resolved_chain_id in _engines:
        _engines[resolved_chain_id].dispose()
        del _engines[resolved_chain_id]
