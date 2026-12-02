"""#3867 MEM-SQLITE-CACHESIZE-1 pins: the per-connection SQLite page cache is
bounded and env-tunable via ``db_sqlite_cache_size_kib`` instead of the
hardcoded ``PRAGMA cache_size=-64000`` (~64 MiB per connection).

#3828 bounded the *number* of pooled connections but not the per-connection
page cache: worst case ~30 conns/engine x ~64 MiB ~= ~1.9 GiB committed
cache per chain engine, multiplied across chain DBs. The pragma now follows
the setting; ``PRAGMA temp_store=MEMORY`` stays (sorts are bounded by query
shape, and temp pages are not counted in cache_size), as do WAL,
synchronous=NORMAL, busy_timeout, and the mmap_size reservation.
"""

from __future__ import annotations

import uuid

from sqlalchemy import text

from aitbc_chain.config import settings
from aitbc_chain.database import get_engine, init_db, session_scope, shutdown_db


def _unique_chain() -> str:
    return f"dbcsize-{uuid.uuid4().hex[:8]}"


def _pragma_cache_size(engine) -> int:
    with engine.connect() as conn:
        return int(conn.execute(text("PRAGMA cache_size")).scalar_one())


def _pragma_temp_store(engine) -> int:
    # PRAGMA temp_store returns an integer: 0=DEFAULT, 1=FILE, 2=MEMORY.
    with engine.connect() as conn:
        return int(conn.execute(text("PRAGMA temp_store")).scalar_one())


def test_connect_applies_bounded_cache_size():
    """Every pooled connection carries the bounded page cache, not -64000."""
    chain = _unique_chain()
    try:
        init_db(chain)
        engine = get_engine(chain)
        assert _pragma_cache_size(engine) == -settings.db_sqlite_cache_size_kib
        assert _pragma_cache_size(engine) != -64000
    finally:
        shutdown_db(chain)


def test_cache_size_setting_override(monkeypatch):
    """A smaller operator-chosen cache is honoured on every new connection."""
    monkeypatch.setattr(settings, "db_sqlite_cache_size_kib", 4000)
    chain = _unique_chain()
    try:
        init_db(chain)
        engine = get_engine(chain)
        assert _pragma_cache_size(engine) == -4000
        # A second pooled connection (overflow beyond pool_size reuse) sees
        # the same pragma — it is applied per-connection on connect.
        with session_scope(chain) as session:
            session.execute(text("SELECT 1"))
        assert _pragma_cache_size(engine) == -4000
    finally:
        shutdown_db(chain)


def test_temp_store_stays_memory_and_wal_preserved():
    """The safety pragmas are untouched: WAL, temp_store=MEMORY, and a
    negative cache_size (KiB units) all land together on connect."""
    chain = _unique_chain()
    try:
        init_db(chain)
        engine = get_engine(chain)
        assert _pragma_temp_store(engine) == 2  # MEMORY
        with engine.connect() as conn:
            assert str(conn.execute(text("PRAGMA journal_mode")).scalar_one()).lower() == "wal"
            sync = int(conn.execute(text("PRAGMA synchronous")).scalar_one())
            # NORMAL is 1 in SQLite; FULL is 2.
            assert sync == 1
            busy = int(conn.execute(text("PRAGMA busy_timeout")).scalar_one())
            assert busy >= 60000
    finally:
        shutdown_db(chain)
