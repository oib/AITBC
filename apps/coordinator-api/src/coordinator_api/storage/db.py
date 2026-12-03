"""
Unified database configuration for AITBC Coordinator API

Provides SQLite and PostgreSQL support with connection pooling.
"""

from __future__ import annotations

from collections.abc import AsyncGenerator, Callable, Generator
from contextlib import asynccontextmanager, contextmanager

from sqlalchemy import Engine, create_engine
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine
from sqlmodel import Session
from sqlalchemy.pool import QueuePool

from aitbc.aitbc_logging import get_logger

from ..config import settings
from ..sqlite_pragmas import install_sqlite_pragmas

logger = get_logger(__name__)

_engine = None
_async_engine = None


def get_engine() -> Engine:
    """Get or create the database engine with connection pooling."""
    global _engine
    if _engine is None:
        effective_url = settings.database.effective_url
        # #3910: parsed backend name, not a substring — "sqlite" inside a
        # postgres DSN's database name must not flip the branch.
        if make_url(effective_url).get_backend_name() == "sqlite":
            _engine = create_engine(
                effective_url,
                echo=settings.db_echo,
                connect_args={"check_same_thread": False, "timeout": 15},
                poolclass=QueuePool,
                pool_size=5,
                max_overflow=10,
                pool_pre_ping=settings.db_pool_pre_ping,
            )
            install_sqlite_pragmas(_engine)
        else:
            _engine = create_engine(
                effective_url,
                echo=settings.db_echo,
                poolclass=QueuePool,
                pool_size=settings.db_pool_size,
                max_overflow=settings.db_max_overflow,
                pool_recycle=settings.db_pool_recycle,
                pool_pre_ping=settings.db_pool_pre_ping,
            )
    return _engine


def init_db() -> Engine:
    """Initialize database engine and ensure the SQLite data directory exists.

    Schema management is Alembic's job. Do not call create_all() here; it can
    create unmanaged schema objects that drift from the migration graph.
    """
    engine = get_engine()
    if engine.dialect.name == "sqlite":
        db_path = engine.url.database
        if db_path:
            from pathlib import Path

            if db_path.startswith("./"):
                db_path = db_path[2:]
            data_dir = Path(db_path).parent
            data_dir.mkdir(parents=True, exist_ok=True)
    return engine


@contextmanager
def session_scope() -> Generator[Session]:
    """Context manager for database sessions."""
    engine = get_engine()
    with Session(engine, expire_on_commit=False) as session:
        yield session


def get_session() -> Generator[Session]:
    """Get a database session."""
    engine = get_engine()
    with Session(engine, expire_on_commit=False) as session:
        yield session


def detached_session_factory(session: Session) -> Callable[[], Session]:
    """Return a factory for independent sessions bound to the same engine.

    Request-scoped sessions are closed by the dependency that created them.
    Background work must therefore keep only the engine binding and open its
    own session once the detached task starts.
    """
    bind = session.get_bind()
    return lambda: Session(bind, expire_on_commit=False)


async def get_async_engine() -> AsyncEngine:
    """Get or create async database engine."""
    global _async_engine
    if _async_engine is None:
        db_config = settings.database
        effective_url = db_config.effective_url
        # #3910: parsed backend name + drivername normalization — the old
        # substring checks both misclassified ("sqlite" inside a postgres
        # DSN's database name) and could double-prefix an already-async
        # sqlite URL ("sqlite:///" is a substring of "sqlite+aiosqlite:///").
        url = make_url(effective_url)
        backend = url.get_backend_name()
        is_sqlite = backend == "sqlite"
        if is_sqlite:
            if not url.drivername.endswith("+aiosqlite"):
                url = url.set(drivername="sqlite+aiosqlite")
        elif backend == "postgresql" and "asyncpg" not in url.drivername:
            url = url.set(drivername="postgresql+asyncpg")
        async_url = url.render_as_string(hide_password=False)
        if is_sqlite:
            # Secondary async pool on sqlite: aiosqlite serializes writers
            # anyway, so the configured 10+20 connection ceiling only holds
            # mostly-idle connections across a respawn.
            _async_engine = create_async_engine(
                async_url,
                echo=settings.db_echo,
                pool_size=2,
                max_overflow=3,
                pool_recycle=settings.db_pool_recycle,
                pool_pre_ping=settings.db_pool_pre_ping,
            )
            install_sqlite_pragmas(_async_engine)
        else:
            _async_engine = create_async_engine(
                async_url,
                echo=settings.db_echo,
                pool_size=settings.db_pool_size,
                max_overflow=settings.db_max_overflow,
                pool_recycle=settings.db_pool_recycle,
                pool_pre_ping=settings.db_pool_pre_ping,
            )
    return _async_engine


@asynccontextmanager
async def async_session_scope() -> AsyncGenerator[AsyncSession]:
    """Async context manager for database sessions."""
    engine = await get_async_engine()
    async with AsyncSession(engine, expire_on_commit=False) as session:
        yield session


async def get_async_session() -> AsyncSession:
    """Get an async database session."""
    engine = await get_async_engine()
    return async_sessionmaker(engine, expire_on_commit=False)()


async def init_async_db() -> None:
    """Initialize async database engine.

    Schema management is Alembic's job. Do not call create_all() here; it can
    create unmanaged schema objects that drift from the migration graph.
    """
    engine = await get_async_engine()
    # Just ensure the engine is created; schema is managed by Alembic.
    _ = engine


async def close_async_db() -> None:
    """Dispose the shared async engine on shutdown.

    Replaces the dead ``database_async.close_async_db`` shim, which disposed a
    module-global engine that nothing ever initialized (#3845). This disposes
    the engine ``get_async_engine``/``init_async_db`` actually created.
    """
    global _async_engine
    if _async_engine is not None:
        logger.info("Closing async database connections...")
        await _async_engine.dispose()
        _async_engine = None
        logger.info("Async database connections closed")
