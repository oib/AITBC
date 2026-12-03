"""
SQLAlchemy connection pooling utilities.
"""

from sqlalchemy import create_engine, event
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import AsyncAdaptedQueuePool, QueuePool, StaticPool

from aitbc.aitbc_logging import get_logger

from .ssl_args import build_ssl_arg

logger = get_logger(__name__)


def _install_sqlite_pragmas(sync_engine) -> None:
    """#3869 recipe on every pooled sqlite connection: WAL +
    synchronous=NORMAL + busy_timeout=30000. No-op semantics for non-sqlite
    callers is the caller's job — check the dialect first."""
    dialect_name = getattr(getattr(sync_engine, "dialect", None), "name", None)
    if dialect_name != "sqlite":
        return

    @event.listens_for(sync_engine, "connect")
    def _apply_sqlite_pragmas(dbapi_conn: object, _record: object) -> None:
        cursor = dbapi_conn.cursor()  # type: ignore[attr-defined]
        try:
            cursor.execute("PRAGMA journal_mode=WAL")
            cursor.execute("PRAGMA synchronous=NORMAL")
            cursor.execute("PRAGMA busy_timeout=30000")
        finally:
            cursor.close()


def create_pooled_engine(
    database_url: str,
    pool_size: int = 10,
    max_overflow: int = 20,
    pool_recycle: int = 3600,
    pool_pre_ping: bool = True,
    echo: bool = False,
    use_static_pool: bool = False,
):
    """
    Create SQLAlchemy engine with connection pooling.

    Args:
        database_url: Database connection URL
        pool_size: Size of connection pool
        max_overflow: Maximum overflow connections
        pool_recycle: Connection recycle time in seconds
        pool_pre_ping: Test connections before using
        echo: Enable SQL query logging
        use_static_pool: Use StaticPool for SQLite (single connection)

    Returns:
        SQLAlchemy engine with connection pooling
    """
    # #3910: dialect detection via the parsed backend name — a substring
    # check misclassifies e.g. a postgres DSN whose database is named
    # "sqlite_audit".
    is_sqlite = make_url(database_url).get_backend_name() == "sqlite"
    if is_sqlite and use_static_pool:
        # SQLite with StaticPool (single connection, suitable for tests)
        engine = create_engine(
            database_url,
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
            echo=echo,
            pool_pre_ping=pool_pre_ping,
        )
        _install_sqlite_pragmas(engine)
    elif is_sqlite:
        # SQLite with QueuePool (limited pooling support)
        engine = create_engine(
            database_url,
            connect_args={"check_same_thread": False, "timeout": 30},
            poolclass=QueuePool,
            pool_size=min(pool_size, 5),  # SQLite has limited concurrent access
            max_overflow=max_overflow,
            pool_recycle=pool_recycle,
            pool_pre_ping=pool_pre_ping,
            echo=echo,
        )
        _install_sqlite_pragmas(engine)
    else:
        # PostgreSQL/MySQL with full connection pooling
        engine = create_engine(
            database_url,
            poolclass=QueuePool,
            pool_size=pool_size,
            max_overflow=max_overflow,
            pool_recycle=pool_recycle,
            pool_pre_ping=pool_pre_ping,
            echo=echo,
        )
    return engine


def create_pooled_sessionmaker(engine, autoflush: bool = False, autocommit: bool = False, expire_on_commit: bool = False):
    """
    Create session factory with connection pooling.

    Args:
        engine: SQLAlchemy engine
        autoflush: Enable autoflush
        autocommit: Enable autocommit
        expire_on_commit: Expire objects on commit — keep False (fleet
            convention, #1585) so post-commit attribute reads do not raise
            DetachedInstanceError; callers needing fresh values refresh
            explicitly.

    Returns:
        Session factory
    """
    return sessionmaker(bind=engine, autoflush=autoflush, autocommit=autocommit, expire_on_commit=expire_on_commit)


def create_async_pooled_engine(
    database_url: str,
    pool_size: int = 10,
    max_overflow: int = 20,
    pool_recycle: int = 3600,
    pool_pre_ping: bool = True,
    echo: bool = False,
):
    """
    Create async SQLAlchemy engine with connection pooling.

    Args:
        database_url: Database connection URL
        pool_size: Size of connection pool
        max_overflow: Maximum overflow connections
        pool_recycle: Connection recycle time in seconds
        pool_pre_ping: Test connections before using
        echo: Enable SQL query logging

    Returns:
        Async SQLAlchemy engine with connection pooling
    """
    # #3910: this factory is the shared service-engine path — dialect
    # detection goes through the parsed backend name, driver qualifiers are
    # normalized via make_url (never substring replaces: "sqlite:///" is a
    # substring of "sqlite+aiosqlite:///" and would double-prefix), postgres
    # gets the shared ssl arg, and sqlite gets the #3869 pragmas.
    url = make_url(database_url)
    backend = url.get_backend_name()
    if backend == "sqlite" and not url.drivername.endswith("+aiosqlite"):
        url = url.set(drivername="sqlite+aiosqlite")
    elif backend == "postgresql" and "asyncpg" not in url.drivername:
        url = url.set(drivername="postgresql+asyncpg")

    kwargs: dict[str, object] = {
        "poolclass": AsyncAdaptedQueuePool,
        "pool_size": pool_size,
        "max_overflow": max_overflow,
        "pool_recycle": pool_recycle,
        "pool_pre_ping": pool_pre_ping,
        "echo": echo,
    }
    if backend == "postgresql":
        # asyncpg TLS goes through connect_args — a DSN cannot carry an
        # SSLContext (same reasoning as pool-hub/governance).
        kwargs["connect_args"] = {"ssl": build_ssl_arg()}

    engine = create_async_engine(url.render_as_string(hide_password=False), **kwargs)
    if engine.dialect.name == "sqlite":
        _install_sqlite_pragmas(engine.sync_engine)
    return engine


def create_async_pooled_sessionmaker(engine, expire_on_commit: bool = False):
    """
    Create async session factory with connection pooling.

    Args:
        engine: Async SQLAlchemy engine
        expire_on_commit: Expire objects on commit

    Returns:
        Async session factory
    """
    return async_sessionmaker(engine, expire_on_commit=expire_on_commit)
