"""#3828 MEM-RPC-SQLITE-POOL-1 pins: chain SQLite engines use a bounded
QueuePool so per-connection page caches are shared and reused instead of
multiplied by NullPool's fresh-connection-per-session behaviour.

NullPool was introduced deliberately (#344558e9af) to avoid long-lived WAL
snapshots from the old StaticPool single shared connection. QueuePool keeps
that property — each checkout is an exclusive connection and sessions close
their transactions — while bounding the connection count so the ~64MiB
per-connection page caches are shared rather than replicated under the RPC's
wide threadpool. ``db_sqlite_pool_size <= 0`` restores NullPool semantics.
"""

from __future__ import annotations

import uuid

from sqlalchemy import event, text
from sqlalchemy.pool import NullPool, QueuePool

from aitbc_chain.config import settings
from aitbc_chain.database import get_engine, init_db, session_scope, shutdown_db


def _unique_chain() -> str:
    return f"dbpool-{uuid.uuid4().hex[:8]}"


def test_chain_engine_uses_bounded_queue_pool():
    chain = _unique_chain()
    try:
        init_db(chain)
        engine = get_engine(chain)
        assert isinstance(engine.pool, QueuePool)
        assert engine.pool.size() == settings.db_sqlite_pool_size
        assert engine.pool._max_overflow == settings.db_sqlite_pool_max_overflow
    finally:
        shutdown_db(chain)


def test_sequential_sessions_reuse_pooled_connection():
    """Two sequential session_scope blocks must reuse the same underlying
    sqlite connection — page cache (and pragmas) persist across sessions,
    which is the memory win over NullPool."""
    chain = _unique_chain()
    try:
        init_db(chain)
        engine = get_engine(chain)
        # Drop pooled connections so the count below isolates session_scope
        # behaviour: NullPool would fire one connect per session, QueuePool
        # fires once and reuses the connection for the second session.
        engine.dispose()
        connects: list[object] = []
        event.listen(engine, "connect", lambda *args: connects.append(args))
        with session_scope(chain) as session:
            session.execute(text("SELECT 1"))
        with session_scope(chain) as session:
            session.execute(text("SELECT 1"))
        assert len(connects) == 1
    finally:
        shutdown_db(chain)


def test_pool_size_zero_falls_back_to_nullpool(monkeypatch):
    monkeypatch.setattr(settings, "db_sqlite_pool_size", 0)
    chain = _unique_chain()
    try:
        init_db(chain)
        engine = get_engine(chain)
        assert isinstance(engine.pool, NullPool)
    finally:
        shutdown_db(chain)
