"""#4615: ``wait_for_database_ready`` gates PostgreSQL startup on real
connectivity.

``postgresql@<cluster>`` reports active (forking) before the postmaster
accepts connections, so DB-backed startup paths probe until ``SELECT 1``
succeeds instead of crash-looping on the first connect. The probe must be a
no-op for non-PostgreSQL dialects (sqlite/dev deployments are untouched) and
must surface the last error once the timeout expires.
"""

from __future__ import annotations

import pytest
from sqlalchemy import create_engine
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import create_async_engine

from aitbc.database.readiness import wait_for_database_ready, wait_for_database_ready_async


class _Dialect:
    def __init__(self, name: str) -> None:
        self.name = name


class _SyncConn:
    def __init__(self, engine: _FakeSyncEngine) -> None:
        self._engine = engine

    def __enter__(self) -> _SyncConn:
        self._engine.connect_calls += 1
        if self._engine.failures > 0:
            self._engine.failures -= 1
            raise OperationalError("SELECT 1", {}, Exception("the database system is starting up"))
        return self

    def __exit__(self, *exc: object) -> None:
        return None

    def execute(self, _stmt: object) -> None:
        return None


class _FakeSyncEngine:
    def __init__(self, dialect: str, failures: int = 0) -> None:
        self.dialect = _Dialect(dialect)
        self.failures = failures
        self.connect_calls = 0

    def connect(self) -> _SyncConn:
        return _SyncConn(self)


class _AsyncConnCtx:
    def __init__(self, engine: _FakeAsyncEngine) -> None:
        self._engine = engine

    async def __aenter__(self) -> _AsyncConnCtx:
        self._engine.connect_calls += 1
        if self._engine.failures > 0:
            self._engine.failures -= 1
            raise OperationalError("SELECT 1", {}, Exception("the database system is in recovery mode"))
        return self

    async def __aexit__(self, *exc: object) -> None:
        return None

    async def execute(self, _stmt: object) -> None:
        return None


class _FakeAsyncEngine:
    def __init__(self, dialect: str, failures: int = 0) -> None:
        self.dialect = _Dialect(dialect)
        self.failures = failures
        self.connect_calls = 0

    def connect(self) -> _AsyncConnCtx:
        return _AsyncConnCtx(self)


def test_sync_sqlite_is_noop() -> None:
    engine = create_engine("sqlite:///:memory:")
    wait_for_database_ready(engine, service="test")
    engine.dispose()


async def test_async_sqlite_is_noop() -> None:
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    await wait_for_database_ready_async(engine, service="test")
    await engine.dispose()


def test_sync_non_postgres_dialect_never_connects() -> None:
    engine = _FakeSyncEngine("sqlite", failures=99)
    wait_for_database_ready(engine, service="test")
    assert engine.connect_calls == 0


async def test_async_non_postgres_dialect_never_connects() -> None:
    engine = _FakeAsyncEngine("sqlite", failures=99)
    await wait_for_database_ready_async(engine, service="test")
    assert engine.connect_calls == 0


def test_sync_postgres_retries_until_ready() -> None:
    engine = _FakeSyncEngine("postgresql", failures=2)
    wait_for_database_ready(engine, timeout=5, interval=0.01, service="test")
    assert engine.connect_calls == 3


async def test_async_postgres_retries_until_ready() -> None:
    engine = _FakeAsyncEngine("postgresql", failures=2)
    await wait_for_database_ready_async(engine, timeout=5, interval=0.01, service="test")
    assert engine.connect_calls == 3


def test_sync_postgres_timeout_raises_last_error() -> None:
    engine = _FakeSyncEngine("postgresql", failures=99)
    with pytest.raises(OperationalError, match="starting up"):
        wait_for_database_ready(engine, timeout=0.05, interval=0.01, service="test")
    assert engine.connect_calls >= 2


async def test_async_postgres_timeout_raises_last_error() -> None:
    engine = _FakeAsyncEngine("postgresql", failures=99)
    with pytest.raises(OperationalError, match="recovery mode"):
        await wait_for_database_ready_async(engine, timeout=0.05, interval=0.01, service="test")
    assert engine.connect_calls >= 2
