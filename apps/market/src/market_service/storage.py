"""
Database session management for Market service
"""

import json
import traceback
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime
from decimal import Decimal
from collections.abc import Callable
from typing import Any, cast

from aitbc_shared import MarketOffer
from sqlalchemy import inspect, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import select

from aitbc.aitbc_logging import get_logger
from aitbc.constants import DATA_DIR
from aitbc.database.pooling import create_async_pooled_engine
from aitbc.database.readiness import wait_for_database_ready_async
from aitbc.database.target import resolve_service_database_url
from aitbc.env_compat import market_getenv

# Importing the models is what puts them on `market_metadata`; create_all builds nothing
# otherwise. This service's own tables live there rather than on the global SQLModel registry --
# see domain/base.py (V23-72).
from .domain import market as _models  # noqa: F401
from .domain.base import market_metadata

# #1840: tables whose models were removed in the dead-table cleanup — dropped
# idempotently at startup since this service has no migration chain.
_DEAD_GLOBAL_MARKET_TABLES = (
    "marketplace_regions",
    "global_marketplace_configs",
    "global_marketplace_offers",
    "global_marketplace_transactions",
    "global_marketplace_analytics",
    "global_marketplace_governance",
)

# #2859: partial unique indexes backing client_ref idempotency. Scope is
# buyer_address when present ('' counts as absent — the replay lookup treats
# it as no buyer), else client_id — the same scoping
# _find_inflight_job_by_client_ref uses. Only in-flight states are covered,
# matching the replay rule that a finished job under the same ref is new.
# Both SQLite and Postgres support partial unique indexes.
_CLIENT_REF_UNIQUE_INDEXES = (
    """CREATE UNIQUE INDEX IF NOT EXISTS uq_marketjob_clientref_buyer
       ON marketplace_jobs (client_ref, buyer_address)
       WHERE client_ref IS NOT NULL AND state IN ('QUEUED', 'RUNNING')
         AND buyer_address IS NOT NULL AND buyer_address <> ''""",
    """CREATE UNIQUE INDEX IF NOT EXISTS uq_marketjob_clientref_client
       ON marketplace_jobs (client_ref, client_id)
       WHERE client_ref IS NOT NULL AND state IN ('QUEUED', 'RUNNING')
         AND (buyer_address IS NULL OR buyer_address = '') AND client_id IS NOT NULL""",
)

logger = get_logger(__name__)

# Expected failure surface for the best-effort column backfill below:
# sqlalchemy DDL/DBAPI errors plus data-shape errors from literal building.
# RuntimeError covers abort-style raises; genuine BaseExceptions still
# propagate (#1862).
_OPS_ERRORS = (
    OSError,
    ValueError,
    KeyError,
    TypeError,
    AttributeError,
    RuntimeError,
    SQLAlchemyError,
)
DEFAULT_DB = f"sqlite+aiosqlite:///{DATA_DIR}/data/marketplace_service.db"
# #3910: MARKET_DATABASE_URL (and its deprecated MARKETPLACE_ alias) stays
# the service-specific override; everything else resolves through the shared
# PG-TARGET-1 resolver like trading/gpu/governance — DB_TYPE+DB_* win, then
# DATABASE_URL, then the sqlite default.
_market_override = market_getenv("MARKET_DATABASE_URL")
DATABASE_URL = (
    _market_override
    if _market_override
    else resolve_service_database_url(default_url=DEFAULT_DB, default_db_name="aitbc_market")
)
# Shared pooled factory — postgres gets pool kwargs + ssl connect_arg,
# sqlite gets the #3869 WAL/busy_timeout pragmas.
engine = create_async_pooled_engine(DATABASE_URL, echo=False)


def _dsn_log_summary(url: str) -> str:
    """#2615: dialect/host/database only — never the password.

    ``MARKET_DATABASE_URL`` is a Postgres DSN that can carry credentials;
    logging it raw wrote the password into the journal on every import.
    """
    try:
        from sqlalchemy.engine import make_url

        parsed = make_url(url)
        host = parsed.host or ""
        if parsed.port:
            host = f"{host}:{parsed.port}"
        return f"{parsed.drivername or parsed.get_backend_name()}://{host}/{parsed.database or ''}"
    # a malformed DSN must not break import logging
    except Exception:  # noqa: BLE001
        return "unparseable"


logger.info(
    "Storage module loaded: engine=%s, DATABASE_URL=%s",
    engine,
    _dsn_log_summary(DATABASE_URL),
)


def _format_default_value(value: Any) -> str | None:
    """Convert a Python default value into an SQL literal for ALTER TABLE."""
    if value is None:
        return None
    if isinstance(value, int | float | bool):
        return str(value)
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, str):
        escaped = value.replace("'", "''")
        return f"'{escaped}'"
    if isinstance(value, list | dict):
        return f"'{json.dumps(value).replace(chr(39), chr(39) + chr(39))}'"
    if isinstance(value, datetime):
        return f"'{value.isoformat()}'"
    return None


def _ensure_table_columns_sync(conn, table) -> None:
    """Add columns that exist in the model but are missing from the live table."""
    inspector = inspect(conn)
    dialect = conn.dialect

    if table.name not in inspector.get_table_names():
        return

    existing_column_names = {col["name"] for col in inspector.get_columns(table.name)}

    for col in table.columns:
        if col.name in existing_column_names:
            continue

        type_str = dialect.type_compiler.process(col.type)
        parts = [f"{col.name} {type_str}"]

        default_literal: str | None = None
        if col.default is not None and col.default.arg is not None:
            default_literal = _format_default_value(col.default.arg)
        elif col.server_default is not None and col.server_default.arg is not None:
            default_literal = str(col.server_default.arg)

        if default_literal is not None:
            parts.append(f"DEFAULT {default_literal}")

        if col.nullable is False and default_literal is not None and default_literal != "NULL":
            parts.append("NOT NULL")

        try:
            conn.execute(text(f"ALTER TABLE {table.name} ADD COLUMN {' '.join(parts)}"))
            logger.info("Added missing column %s.%s", table.name, col.name)
        except _OPS_ERRORS as e:
            logger.warning("Could not add column %s.%s: %s", table.name, col.name, e)


async def init_db() -> None:
    """Initialize database tables.

    Two registries, deliberately. This service's own twelve tables are on
    `market_metadata`. `MarketOffer` is not one of ours -- it is a single class in
    `packages/aitbc-shared` that we share with coordinator-api, so it stays on the global
    SQLModel registry and is named here explicitly.

    Naming it explicitly is the point of the change. `create_all` over the whole global
    registry also built `job_payments`, `market_bid` and `payment_escrows`, which this
    service has no model for and never reads or writes; they arrived only because something in
    the import graph had touched them. `create_all` never drops, so databases that already have
    those three keep them (V23-72).
    """
    # #4615: postgresql@<cluster> reports active before accepting connections.
    await wait_for_database_ready_async(engine, service="market")
    # Straight off the class, not looked up in `SQLModel.metadata`: two test conftests mutate
    # that registry -- one clears it, the other removes every table it does not own -- and a
    # name lookup then raises KeyError for a table that is perfectly intact. The `Table` object
    # the class holds survives being unregistered. The ignore is because SQLModel declares
    # `__tablename__` but not `__table__`, which SQLAlchemy adds when the class is mapped.
    shared = MarketOffer.__table__  # type: ignore[attr-defined]
    async with engine.begin() as conn:
        await conn.run_sync(market_metadata.create_all)
        # #1840: the global_marketplace_* mirror models were removed — this
        # service has no alembic chain, so drop their (empty, census-verified)
        # tables here; create_all never drops on its own. CASCADE on Postgres
        # so residual FKs inside the dead cohort cannot block startup;
        # SQLite has no CASCADE clause.
        cascade = " CASCADE" if engine.dialect.name == "postgresql" else ""
        for dead in _DEAD_GLOBAL_MARKET_TABLES:
            await conn.execute(text(f'DROP TABLE IF EXISTS "{dead}"{cascade}'))
        await conn.run_sync(lambda sync_conn: shared.create(sync_conn, checkfirst=True))
        for table in list(market_metadata.sorted_tables) + [shared]:
            await conn.run_sync(
                cast(Callable[[Any], None], lambda sync_conn, t=table: _ensure_table_columns_sync(sync_conn, t))
            )
        await _ensure_bid_tx_hash_unique(conn)
        # #2859: client_ref idempotency is lookup-then-insert — concurrent
        # creates with the same ref both miss the replay check and duplicate
        # job+payment rows. Partial unique indexes make the DB the arbiter:
        # one in-flight (QUEUED/RUNNING) job per (client_ref, scope), where
        # scope is buyer_address, falling back to client_id when no buyer is
        # given — the same scoping _find_inflight_job_by_client_ref uses.
        for stmt in _CLIENT_REF_UNIQUE_INDEXES:
            await conn.execute(text(stmt))
    await _migrate_access_secrets()
    logger.info("Market service database initialized")


async def _ensure_bid_tx_hash_unique(conn) -> None:
    """#2848: one payment settles one bid — the DB backstop for the
    select-then-write spent check in ``complete_bid``.

    ``create_all`` cannot add a constraint to an existing table and this
    service has no migration chain, so the partial unique index is created
    here on every startup (IF NOT EXISTS makes it idempotent on both
    SQLite and Postgres). Pre-existing duplicate tx_hash rows would fail
    creation — logged critical rather than crash-looping the service, but
    the race then stays open until an operator dedupes.
    """
    try:
        await conn.execute(
            text("CREATE UNIQUE INDEX IF NOT EXISTS ux_bids_tx_hash ON bids (tx_hash) WHERE tx_hash IS NOT NULL")
        )
        # #4553: create_all does not add model indexes to pre-existing tables.
        # The sweeper's expired-escrow scan uses this nullable lifecycle marker.
        await conn.execute(
            text("CREATE INDEX IF NOT EXISTS ix_bids_escrow_status ON bids (escrow_status) WHERE escrow_status IS NOT NULL")
        )
    except _OPS_ERRORS as e:
        logger.critical(
            "bids.tx_hash unique index unavailable (%s) — concurrent complete_bid calls can settle one payment twice (#2848)",
            e,
        )


# #3838: page size for the startup access-secret scan. MarketJob.payload
# carries multi-KB JSON — materializing both tables whole made every boot
# proportional to total job history.
_MIGRATE_ACCESS_SECRETS_PAGE_SIZE = 500


async def _migrate_access_secrets() -> None:
    """Hash plaintext access_secret values left by pre-migration versions.

    Idempotent: values that are already 64-char sha256 hexdigests are left
    alone, so this is safe to run on every startup. Covers both the
    ``ipfs_rental_token.access_secret`` column and the ``payload`` JSON
    on ``MarketJob`` rows. Imported lazily so module import order is
    unchanged.

    #3838: the scan is keyset-paged on each table's primary key. Loading
    both tables in full materialized every ``MarketJob.payload`` (multi-KB
    JSON bounded only by the request cap) on every service start. Each page
    is flushed and expunged so the session identity map never retains more
    than one batch; the single commit at the end keeps the writes atomic.
    """
    from .domain.market import IpfsRentalToken, MarketJob
    from .services.market_service import hash_access_secret, is_hashed_secret

    def rehash_token(token: IpfsRentalToken) -> bool:
        if token.access_secret and not is_hashed_secret(token.access_secret):
            token.access_secret = hash_access_secret(token.access_secret)
            return True
        return False

    def rehash_job(job: MarketJob) -> bool:
        payload = job.payload
        if isinstance(payload, dict):
            secret = payload.get("access_secret")
            if secret and not is_hashed_secret(secret):
                payload = dict(payload)
                payload["access_secret"] = hash_access_secret(secret)
                job.payload = payload
                return True
        return False

    changed = 0
    async with AsyncSession(engine, expire_on_commit=False) as session:
        scans: list[tuple[Any, str, Callable[[Any], bool]]] = [
            (IpfsRentalToken, "access_key", rehash_token),
            (MarketJob, "id", rehash_job),
        ]
        for model, pk_name, rehash in scans:
            changed += await _scan_table_for_plaintext_secrets(session, model, pk_name, rehash)
        if changed:
            await session.commit()
            logger.info("Migrated %d plaintext access_secret values to sha256 digests", changed)


async def _scan_table_for_plaintext_secrets(
    session: AsyncSession, model: Any, pk_name: str, rehash: Callable[[Any], bool]
) -> int:
    """#3838: keyset-page one table, applying ``rehash`` to each row.

    ``pk_name`` is the primary-key attribute used for ``pk > last`` paging.
    Each page is flushed and expunged so the session identity map never
    retains more than one batch of (possibly multi-KB) rows; the caller's
    single commit lands all rewrites atomically. Returns rows rewritten.
    """
    pk_col = getattr(model, pk_name)
    changed = 0
    last: Any = None
    while True:
        stmt = select(model).order_by(pk_col).limit(_MIGRATE_ACCESS_SECRETS_PAGE_SIZE)
        if last is not None:
            stmt = stmt.where(pk_col > last)
        rows = list((await session.execute(stmt)).scalars())
        if not rows:
            break
        for row in rows:
            if rehash(row):
                changed += 1
        last = getattr(rows[-1], pk_name)
        # Flush before expunging so pending rewrites are not lost; they
        # still land in the caller's single commit.
        await session.flush()
        session.expunge_all()
    return changed


async def get_session() -> AsyncIterator[AsyncSession]:
    """Get database session"""
    try:
        logger.debug("Creating database session, engine=%s, id=%s", engine, id(engine))
        AsyncSessionClass = AsyncSession
        logger.debug("AsyncSession class: %s, callable: %s", AsyncSessionClass, callable(AsyncSessionClass))
        session = AsyncSessionClass(engine, expire_on_commit=False)
        logger.debug("Session created: %s", session)
        async with session:
            logger.debug("Database session yielded")
            yield session
            logger.debug("Database session closed")
    except Exception as e:
        logger.error("Error in get_session: %s: %s", type(e).__name__, str(e))
        logger.error("Traceback: %s", traceback.format_exc())
        raise


@asynccontextmanager
async def get_session_context() -> AsyncIterator[AsyncSession]:
    """Get database session as context manager"""
    async with AsyncSession(engine, expire_on_commit=False) as session:
        yield session
