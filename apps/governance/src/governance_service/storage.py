"""
Database session management for Governance service
"""

import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

from sqlalchemy import event, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, create_async_engine

from aitbc.aitbc_logging import get_logger
from aitbc.constants import DATA_DIR
from aitbc.database.readiness import wait_for_database_ready_async
from aitbc.database.ssl_args import build_ssl_arg
from aitbc.database.target import resolve_service_database_url

# Importing the models is what puts them on `governance_metadata`; create_all builds nothing
# otherwise. This service's tables live there rather than on the global SQLModel registry --
# see domain/base.py (V23-72).
from .domain import governance as _models  # noqa: F401
from .domain.base import governance_metadata

logger = get_logger(__name__)


def _build_database_url() -> str:
    """Build database URL from environment variables at call time.

    TLS is not expressed here: an `SSLContext` cannot travel in a URL, so it is
    passed through `connect_args` in `_create_engine` instead. See
    `aitbc.database.ssl_args.build_ssl_arg`.
    """
    return resolve_service_database_url(
        default_url=f"sqlite+aiosqlite:///{DATA_DIR}/data/governance_service.db",
        default_db_name="aitbc_governance",
    )


def _create_engine() -> AsyncEngine:
    """Create async engine based on current environment."""
    db_type = os.getenv("DB_TYPE", "sqlite")
    url = _build_database_url()
    kwargs: dict[str, int | bool] = {
        "echo": False,
        "pool_pre_ping": True,
    }
    if db_type == "postgresql":
        kwargs["pool_size"] = 10
        kwargs["max_overflow"] = 20
        return create_async_engine(url, connect_args={"ssl": build_ssl_arg()}, **kwargs)
    return create_async_engine(url, **kwargs)


engine = _create_engine()
if engine.dialect.name == "sqlite":
    # #3869: WAL + busy_timeout on every pooled sqlite connection — same
    # pragmas as market storage (#1761) and coordinator-api (#1560).
    @event.listens_for(engine.sync_engine, "connect")
    def _apply_sqlite_pragmas(dbapi_conn: object, _record: object) -> None:
        cursor = dbapi_conn.cursor()  # type: ignore[attr-defined]
        try:
            cursor.execute("PRAGMA journal_mode=WAL")
            cursor.execute("PRAGMA synchronous=NORMAL")
            cursor.execute("PRAGMA busy_timeout=30000")
        finally:
            cursor.close()


async def init_db() -> None:
    """Initialize database tables.

    For PostgreSQL, Alembic manages schema migrations so we skip create_all.
    For SQLite (dev/test), create tables automatically.
    """
    if os.getenv("DB_TYPE", "sqlite") != "postgresql":
        async with engine.begin() as conn:
            await conn.run_sync(governance_metadata.create_all)

    # #4615: postgresql@<cluster> reports active before accepting connections.
    await wait_for_database_ready_async(engine, service="governance")

    logger.info("Governance service database initialized")


def _alembic_head_revision() -> str | None:
    """Head revision of this service's alembic tree, without a DB connection."""
    try:
        from alembic.config import Config
        from alembic.script import ScriptDirectory
        from alembic.util.exc import CommandError

        app_dir = Path(__file__).resolve().parents[2]
        cfg = Config(str(app_dir / "alembic.ini"))
        cfg.set_main_option("script_location", str(app_dir / "alembic"))
        return ScriptDirectory.from_config(cfg).get_current_head()
    except (CommandError, OSError, ValueError, KeyError, AttributeError, ImportError):
        logger.warning("Could not resolve the alembic script head", exc_info=True)
        return None


async def schema_drift() -> str | None:
    """#3247: reason the schema is behind the code's alembic head, else None.

    ``init_db`` never migrates — only ``run-migrations.sh`` does — so a
    fast-forward deploy leaves ``alembic_version`` behind and every query
    touching a migrated column 500s while /health stays green (#3247:
    votes.voter_address missing on node0/node1/node2). The check:

    - ``alembic_version`` present → every recorded revision must include
      the script head;
    - table absent on SQLite → ``create_all`` built the current-model
      schema, which is head-equivalent — not drift;
    - table absent on PostgreSQL → never migrated — drift.
    """
    head = _alembic_head_revision()
    if head is None:
        return None  # cannot determine — do not block readiness on it
    dialect = engine.url.get_backend_name()
    async with engine.connect() as conn:
        try:
            rows = (await conn.execute(text("SELECT version_num FROM alembic_version"))).all()
        except SQLAlchemyError:
            if dialect == "sqlite":
                return None
            return f"alembic_version table missing on {dialect} (schema never migrated)"
    revisions = {row[0] for row in rows}
    if head not in revisions:
        return f"schema migration pending: alembic_version={sorted(revisions)} head={head}"
    return None


@asynccontextmanager
async def get_session() -> AsyncIterator[AsyncSession]:
    """Get database session"""
    async with AsyncSession(engine, expire_on_commit=False) as session:
        yield session
