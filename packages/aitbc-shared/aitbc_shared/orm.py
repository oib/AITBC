"""
Shared ORM Configuration
Provides shared declarative_base and session handling for AITBC applications
"""

from collections.abc import Iterator
from contextlib import contextmanager

from sqlmodel import Session, SQLModel, create_engine
from sqlalchemy import event
# (registers tables)

from .models import JobPayment, MarketOffer, PaymentEscrow  # noqa: F401

# Engines are cached per URL. A single module-level `_engine` meant the first caller won:
# every later call returned that engine regardless of the database_url passed, so a
# consumer asking for a different database silently read and wrote the first one.
_engines: dict[str, object] = {}

# SQLModel.metadata is global — every SQLModel imported anywhere in the
# process registers on it. init_db scopes create_all to this package's own
# tables so it cannot materialize unrelated apps' tables in the target DB.
_OWN_TABLES = [
    SQLModel.metadata.tables["marketplaceoffer"],
    SQLModel.metadata.tables["job_payments"],
    SQLModel.metadata.tables["payment_escrows"],
]


def get_engine(database_url: str):
    """Get or create the engine for ``database_url``.

    The URL is required: there is deliberately no default — a silent
    CWD-relative ``sqlite:///aitbc.db`` fallback once meant any caller
    that forgot the argument created a stray database in whatever
    directory the process happened to run from.

    Caching is keyed by URL, so asking for a different database gets a different engine.
    """
    url = database_url
    if url not in _engines:
        engine = create_engine(url, echo=False)
        if engine.dialect.name == "sqlite":
            # #1560: WAL + busy_timeout on every pooled sqlite connection —
            # edge/market/trading DBs previously ran on the 5s default
            # timeout with a rollback journal.
            @event.listens_for(engine, "connect")
            def _apply_sqlite_pragmas(dbapi_conn: object, _record: object) -> None:
                cursor = dbapi_conn.cursor()  # type: ignore[attr-defined]
                try:
                    cursor.execute("PRAGMA journal_mode=WAL")
                    cursor.execute("PRAGMA synchronous=NORMAL")
                    cursor.execute("PRAGMA busy_timeout=30000")
                finally:
                    cursor.close()

        _engines[url] = engine
    return _engines[url]


def dispose_engines() -> None:
    """Dispose every cached engine and clear the cache.

    Mainly for tests, which would otherwise leak a connection pool per database URL.
    """
    for engine in _engines.values():
        engine.dispose()  # type: ignore[attr-defined]
    _engines.clear()


def get_session(database_url: str) -> Iterator[Session]:
    """Yield a database session. Intended for FastAPI's ``Depends()``.

    This is a bare generator, which FastAPI's dependency system drives correctly but which
    cannot be used as ``with get_session() as s:`` -- that raises AttributeError. Use
    ``session_scope()`` outside FastAPI.
    """
    engine = get_engine(database_url)
    with Session(engine, expire_on_commit=False) as session:
        yield session


@contextmanager
def session_scope(database_url: str) -> Iterator[Session]:
    """Session as a context manager, for use outside FastAPI.

    ``get_session`` is a plain generator and only works through ``Depends()``; this
    package is described as generic utilities, so calling it directly was an easy and
    silent mistake.
    """
    engine = get_engine(database_url)
    with Session(engine, expire_on_commit=False) as session:
        yield session


def init_db(database_url: str):
    """Create this package's model tables — and only those.

    ``SQLModel.metadata.create_all`` unscoped would create every table
    registered on the global metadata, including models belonging to
    unrelated apps imported into the same process.
    """

    engine = get_engine(database_url)
    SQLModel.metadata.create_all(engine, tables=_OWN_TABLES)
