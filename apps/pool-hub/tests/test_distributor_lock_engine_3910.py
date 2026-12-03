"""#3910 pins: the reward-distributor advisory lock gets a dedicated
NullPool engine so the connection it holds for a whole distribution cycle
never occupies an application-pool slot (app engine is pool_size=N,
max_overflow=0)."""

from __future__ import annotations

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine
from sqlalchemy.pool import NullPool

import poolhub.database as poolhub_db
from poolhub.services.distributor_lock import RewardDistributorLock, distributor_lock


@pytest.fixture
def _reset_engines(monkeypatch):
    monkeypatch.setattr(poolhub_db, "_engine", None)
    monkeypatch.setattr(poolhub_db, "_lock_engine", None)
    monkeypatch.setattr(poolhub_db, "_session_factory", None)
    yield
    poolhub_db._engine = None
    poolhub_db._lock_engine = None
    poolhub_db._session_factory = None


def test_get_lock_engine_is_dedicated_nullpool(_reset_engines):
    engine = poolhub_db.get_lock_engine()
    assert isinstance(engine, AsyncEngine)
    assert isinstance(engine.pool, NullPool)
    # Same DSN as the app engine.
    assert engine.url == poolhub_db.get_engine().url


def test_close_engine_disposes_lock_engine(_reset_engines):
    import asyncio

    poolhub_db.get_lock_engine()
    assert poolhub_db._lock_engine is not None
    asyncio.run(poolhub_db.close_engine())
    assert poolhub_db._lock_engine is None


def test_distributor_lock_uses_conn_engine_when_given():
    """The advisory-lock connection comes from conn_engine, not the app pool."""
    app_engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    lock_engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    try:
        lock = RewardDistributorLock(app_engine, conn_engine=lock_engine)
        assert lock._conn_engine is lock_engine
        # Default stays backwards-compatible: no conn_engine -> app engine.
        assert RewardDistributorLock(app_engine)._conn_engine is app_engine
    finally:
        app_engine.sync_engine.dispose()
        lock_engine.sync_engine.dispose()


@pytest.mark.asyncio
async def test_distributor_lock_context_passes_conn_engine():
    seen: list[object] = []

    class _SpyLock:
        def __init__(self, engine, conn_engine=None):
            seen.append(conn_engine)
            self._conn_engine = conn_engine

        async def acquire(self):
            return False

        async def release(self):
            pass

    import poolhub.services.distributor_lock as dl

    orig = dl.RewardDistributorLock
    dl.RewardDistributorLock = _SpyLock  # type: ignore[assignment]
    try:
        app_engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        lock_engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        try:
            async with distributor_lock(app_engine, lock_engine) as active:
                assert active is False
            assert seen == [lock_engine]
        finally:
            app_engine.sync_engine.dispose()
            lock_engine.sync_engine.dispose()
    finally:
        dl.RewardDistributorLock = orig  # type: ignore[assignment]
