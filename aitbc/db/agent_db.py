"""Database connection and session management for coin requests.

Moved from hermes_service.storage.database in v0.5.9 §1
to provide shared DB access for both the Agent Coordinator and CLI.
"""

import os
from collections.abc import Generator
from pathlib import Path
from contextlib import contextmanager
from typing import Any

from sqlalchemy import Engine, create_engine, event
from sqlalchemy.orm import Session, sessionmaker

from aitbc.aitbc_logging import get_logger
from aitbc.models import Base

logger = get_logger(__name__)

SQLITE_BUSY_TIMEOUT_MS = 30_000


def _env_file_db_hits(env_file: Path) -> tuple[list[str], list[str]]:
    """Return (AGENT_DB_PATH values, HERMES_DB_PATH values) set in one env file."""
    agent_hits: list[str] = []
    hermes_hits: list[str] = []
    try:
        lines = env_file.read_text().splitlines()
    except OSError:
        return agent_hits, hermes_hits
    for line in lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        key, _, value = stripped.partition("=")
        value = value.strip().strip('"').strip("'")
        if not value:
            continue
        if key.strip() == "AGENT_DB_PATH":
            agent_hits.append(value)
        elif key.strip() == "HERMES_DB_PATH":
            hermes_hits.append(value)
    return agent_hits, hermes_hits


def _service_env_db_path() -> str | None:
    """Resolve the ledger path from the service env files under /etc/aitbc.

    The CLI and services run in different environments: a systemd unit gets
    AGENT_DB_PATH from its EnvironmentFile while an interactive ``aitbc``
    invocation does not. Scan /etc/aitbc/*.env so ``aitbc coin-requests``
    lands on the same ledger the coordinator writes — preferring the
    coordinator-api file (the hermes coin-request ledger) over the
    agent-coordinator one.
    """
    etc_dir = Path("/etc/aitbc")
    if not etc_dir.is_dir():
        return None
    agent_hits: list[tuple[str, str]] = []  # (filename, path)
    hermes_hits: list[tuple[str, str]] = []
    try:
        env_files = sorted(etc_dir.glob("*.env"))
    except OSError:
        return None
    for env_file in env_files:
        agent_vals, hermes_vals = _env_file_db_hits(env_file)
        agent_hits.extend((env_file.name, v) for v in agent_vals)
        hermes_hits.extend((env_file.name, v) for v in hermes_vals)
    for hits in (agent_hits, hermes_hits):
        for name, path in hits:
            if "coordinator-api" in name:
                return path
    for hits in (agent_hits, hermes_hits):
        if hits:
            return hits[0][1]
    return None


def get_db_path() -> str:
    """Get database path from environment variable or service env files."""
    explicit = os.getenv("AGENT_DB_PATH") or os.getenv("HERMES_DB_PATH")
    if explicit:
        return explicit
    return _service_env_db_path() or "/var/lib/aitbc/data/agent_coin_requests.db"


def ledger_is_configured() -> bool:
    """True when the coin-request ledger path came from configuration.

    The built-in default (``agent_coin_requests.db``) is what *any* host's
    CLI would otherwise create a private copy of — on followers and shop
    nodes that copy is stale or empty, so ledger *reads* must come from the
    hub agent API instead (#4412). A configured path (explicit env,
    ``--db``, or a service env file under ``/etc/aitbc``) means this host
    really does hold the ledger — the hub, or a failover carrying it.
    """
    return bool(os.getenv("AGENT_DB_PATH") or os.getenv("HERMES_DB_PATH") or _service_env_db_path())


def get_database_url() -> str:
    """Get database URL dynamically."""
    db_path = get_db_path()
    return f"sqlite:///{db_path}"


_engine = None
_SessionLocal = None


def _apply_sqlite_pragmas(dbapi_connection: Any) -> None:
    """Apply WAL + busy_timeout to every pooled sqlite connection (#1751).

    Same pattern as ``coordinator_api.sqlite_pragmas`` (#1560): WAL is
    persistent per database file, but ``busy_timeout``/``synchronous`` are
    per-connection, so they must be set on each new connection. Without this
    the journal mode depended on which raw-sqlite3 path opened the file
    first, and ORM sessions fell back to pysqlite's ~5s default timeout —
    concurrent writers surfaced ``database is locked`` as 500s.
    """
    cursor = dbapi_connection.cursor()
    try:
        cursor.execute("PRAGMA journal_mode=WAL")
        cursor.execute("PRAGMA synchronous=NORMAL")
        cursor.execute(f"PRAGMA busy_timeout={SQLITE_BUSY_TIMEOUT_MS}")
    finally:
        cursor.close()


def get_engine() -> Engine:
    """Get or create database engine."""
    global _engine
    if _engine is None:
        _engine = create_engine(get_database_url(), connect_args={"check_same_thread": False}, echo=False)
        if _engine.dialect.name == "sqlite":
            event.listen(_engine, "connect", lambda dbapi_conn, _record: _apply_sqlite_pragmas(dbapi_conn))
    return _engine


# #3403: the WS raw-SQL writer used to store created_at/expires_at/approved_at
# with ``datetime.isoformat()`` ('T' separator) while the ORM stores
# 'YYYY-MM-DD HH:MM:SS.ffffff' — TEXT comparisons then mis-ordered the two
# encodings and each budget gate ignored half the ledger. New writes use the
# ORM encoding and every comparison goes through julianday(); this UPDATE
# rewrites any legacy 'T' rows once so the stored formats converge.
NORMALIZE_COIN_REQUEST_TIMESTAMPS_SQL = (
    "UPDATE coin_requests SET "
    "created_at = REPLACE(created_at, 'T', ' '), "
    "expires_at = REPLACE(expires_at, 'T', ' '), "
    "approved_at = REPLACE(approved_at, 'T', ' ') "
    "WHERE substr(created_at, 11, 1) = 'T' OR substr(expires_at, 11, 1) = 'T' "
    "OR substr(approved_at, 11, 1) = 'T'"
)

# #3396: at most one live (PENDING/LOCKED) escrow per task_id. The
# coordinator's lookup-or-create is atomic in-process, but the durable
# row is the backstop — a second active row for the same task_id means two
# LOCKED entries on one on-chain escrow. Terminal rows stay allowed: a
# task_id accumulates released/refunded predecessors over resubmissions.
# IF NOT EXISTS keeps this idempotent across restarts; a pre-existing
# violation is logged, not fatal — the in-process lock still prevents new
# duplicates and the error stays loud until the rows are cleaned up.
TASK_ESCROWS_ACTIVE_TASK_UNIQUE_SQL = (
    "CREATE UNIQUE INDEX IF NOT EXISTS uq_task_escrows_active_task_id "
    "ON task_escrows (task_id) WHERE status IN ('PENDING', 'LOCKED')"
)


def init_db() -> None:
    """Initialize database and create tables."""
    engine = get_engine()
    Base.metadata.create_all(bind=engine)
    with engine.begin() as conn:
        # #5170: create_all never ALTERs — a pre-existing coin_requests table
        # lacks executed_at, and the budget window SQL reads it on every
        # registration and execute. Same PRAGMA+ALTER pattern as the WS
        # writer's _ensure_agent_db_columns (the raw schema and the ORM table
        # are the same file, so either path converges the other).
        columns = {row[1] for row in conn.exec_driver_sql("PRAGMA table_info(coin_requests)")}
        if "executed_at" not in columns:
            conn.exec_driver_sql("ALTER TABLE coin_requests ADD COLUMN executed_at DATETIME")
        # #5171: same shape for sender_proven — the prior-grant probe reads it
        # on every registration.
        if "sender_proven" not in columns:
            conn.exec_driver_sql("ALTER TABLE coin_requests ADD COLUMN sender_proven INTEGER")
        conn.exec_driver_sql(NORMALIZE_COIN_REQUEST_TIMESTAMPS_SQL)
        try:
            conn.exec_driver_sql(TASK_ESCROWS_ACTIVE_TASK_UNIQUE_SQL)
        # dirty pre-existing rows must not brick startup
        except Exception as e:  # noqa: BLE001
            logger.error(
                "Could not create uq_task_escrows_active_task_id (duplicate active task_id rows exist?): %s",
                e,
            )


def get_session_local() -> sessionmaker[Session]:
    """Get session local factory."""
    global _SessionLocal
    if _SessionLocal is None:
        _SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=get_engine(), expire_on_commit=False)
    return _SessionLocal


@contextmanager
def get_db_session() -> Generator[Session]:
    """Context manager for database sessions."""
    session_local = get_session_local()
    session = session_local()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()
