from __future__ import annotations

from collections.abc import AsyncGenerator

from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from aitbc.database.ssl_args import build_ssl_arg

from .settings import settings

_engine: AsyncEngine | None = None
_session_factory: async_sessionmaker[AsyncSession] | None = None
# #3910: the reward-distributor advisory lock holds ONE connection for a
# whole distribution cycle. On the app engine (pool_size=N, max_overflow=0)
# that conn is a pooled slot starved from real work — a dedicated NullPool
# engine gives the lock its own connection that never consumes pool slots.
_lock_engine: AsyncEngine | None = None


def create_engine() -> AsyncEngine:
    global _engine, _session_factory
    if _engine is None:
        # asyncpg TLS goes through connect_args -- a DSN cannot carry an
        # SSLContext. `build_ssl_arg` resolves DB_SSLMODE/PGSSLMODE with a
        # `prefer` default; it exists because asyncpg's own `~/.postgresql`
        # lookups die under this unit's ProtectHome=yes sandbox.
        _engine = create_async_engine(
            settings.postgres_dsn,
            pool_size=settings.postgres_pool_max,
            max_overflow=0,
            pool_pre_ping=True,
            connect_args={"ssl": build_ssl_arg()},
        )
        _session_factory = async_sessionmaker(
            bind=_engine,
            expire_on_commit=False,
            autoflush=False,
        )
    return _engine


def get_engine() -> AsyncEngine:
    if _engine is None:
        return create_engine()
    return _engine


def get_lock_engine() -> AsyncEngine:
    """Dedicated engine for the distributor advisory lock (#3910).

    ``NullPool``: ``connect()`` opens a fresh DBAPI connection and
    ``close()`` really closes it — exactly one connection exists at a time,
    outside the application pool entirely.
    """
    global _lock_engine
    if _lock_engine is None:
        _lock_engine = create_async_engine(
            settings.postgres_dsn,
            poolclass=NullPool,
            connect_args={"ssl": build_ssl_arg()},
        )
    return _lock_engine


def get_session_factory() -> async_sessionmaker[AsyncSession]:
    if _session_factory is None:
        create_engine()
    if _session_factory is None:
        raise RuntimeError("Database session factory not initialized")
    return _session_factory


async def get_session() -> AsyncGenerator[AsyncSession]:
    session_factory = get_session_factory()
    async with session_factory() as session:
        yield session


# Alias used by routers and tests that expect the older dependency name
get_db = get_session


async def close_engine() -> None:
    global _engine, _lock_engine
    if _engine is not None:
        await _engine.dispose()
        _engine = None
    if _lock_engine is not None:
        await _lock_engine.dispose()
        _lock_engine = None
