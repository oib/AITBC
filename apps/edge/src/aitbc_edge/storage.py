"""Database session management for Edge API Service"""

import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from aitbc.aitbc_logging import get_logger
from aitbc.database.readiness import wait_for_database_ready_async

from .config import settings

logger = get_logger(__name__)


def _get_async_db_url() -> str:
    """Get the async-compatible database URL from settings."""
    url: str = settings.database.effective_url
    if url.startswith("sqlite://"):
        return url.replace("sqlite://", "sqlite+aiosqlite://", 1)
    if url.startswith("postgresql://"):
        return url.replace("postgresql://", "postgresql+asyncpg://", 1)
    return url


DATABASE_URL = _get_async_db_url()
if DATABASE_URL.startswith("sqlite"):
    db_path = DATABASE_URL.replace("sqlite+aiosqlite:///", "").split("?")[0]
    db_dir = os.path.dirname(db_path)
    if db_dir and (not os.path.exists(db_dir)):
        os.makedirs(db_dir, exist_ok=True)
        logger.info("Created database directory: %s", db_dir)
engine = create_async_engine(DATABASE_URL, echo=False, pool_size=10, max_overflow=20, pool_pre_ping=True, pool_recycle=3600)


if engine.dialect.name == "sqlite":
    # MEM-SQLITE-PRAGMA-RESIDUAL-1 (#3909): WAL + busy_timeout parity with the
    # #3869 recipe — without it pooled aiosqlite connections ran the rollback
    # journal with pysqlite's ~5s default busy wait. Listeners go on the
    # sync_engine: AsyncEngine rejects async "connect" events.
    @event.listens_for(engine.sync_engine, "connect")
    def _apply_sqlite_pragmas(dbapi_conn: Any, _record: Any) -> None:
        cursor = dbapi_conn.cursor()
        try:
            cursor.execute("PRAGMA journal_mode=WAL")
            cursor.execute("PRAGMA synchronous=NORMAL")
            cursor.execute("PRAGMA busy_timeout=30000")
        finally:
            cursor.close()


async def init_db() -> None:
    """Schema is Alembic's job — the unit's ``ExecStartPre`` runs
    ``alembic upgrade head`` before this process starts (#3230).

    ``create_all`` here used to build every model table outside migration
    tracking — the same wedge hazard as pool-hub #3213 if a start ever
    preceded the migration run. The baseline revision
    (``0001b2c3d4e5``) ``create_all``s the same metadata, so Alembic alone
    produces the full schema.
    """
    # #4615: postgresql@<cluster> reports active before accepting connections.
    await wait_for_database_ready_async(engine, service="edge")
    logger.info("Edge API database initialized (schema managed by Alembic)")


@asynccontextmanager
async def get_session() -> AsyncIterator[AsyncSession]:
    """Get database session"""
    async with AsyncSession(engine, expire_on_commit=False) as session:
        yield session
