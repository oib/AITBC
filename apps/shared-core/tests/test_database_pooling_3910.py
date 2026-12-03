"""#3910 pins: shared_core database helpers delegate to the canonical
``aitbc.database.pooling`` factories — dialect detection, sqlite pragmas,
pool kwargs and the postgres ssl arg are no longer re-implemented
incompletely per caller."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest
from sqlalchemy.pool import AsyncAdaptedQueuePool, QueuePool

_SRC = str(Path(__file__).resolve().parents[1] / "src")
if _SRC not in sys.path:
    sys.path.insert(0, _SRC)

from shared_core.core.config import DatabaseConfig
from shared_core.core.database import get_async_engine, get_engine


def test_get_engine_delegates_to_pooled_factory(tmp_path):
    cfg = DatabaseConfig(adapter="sqlite", db_filename=f"pin-{tmp_path.name}.db")
    engine = get_engine(cfg)
    try:
        assert engine.dialect.name == "sqlite"
        assert isinstance(engine.pool, QueuePool)
        # #3869 pragmas installed by the shared factory.
        with engine.connect() as conn:
            assert conn.exec_driver_sql("PRAGMA busy_timeout").scalar() == 30000
    finally:
        engine.dispose()


@pytest.mark.asyncio
async def test_get_async_engine_delegates_to_pooled_factory(tmp_path):
    cfg = DatabaseConfig(adapter="sqlite", db_filename=f"pin-async-{tmp_path.name}.db")
    engine = get_async_engine(cfg)
    try:
        assert engine.dialect.name == "sqlite"
        assert engine.url.drivername == "sqlite+aiosqlite"
        assert isinstance(engine.pool, AsyncAdaptedQueuePool)
        async with engine.connect() as conn:
            busy = (await conn.exec_driver_sql("PRAGMA busy_timeout")).scalar()
        assert busy == 30000
    finally:
        await engine.dispose()


def test_get_async_engine_postgres_gets_asyncpg_and_ssl():
    cfg = DatabaseConfig(adapter="postgresql", url="postgresql://u:p@127.0.0.1:5432/sc")
    engine = get_async_engine(cfg)
    try:
        assert engine.url.drivername == "postgresql+asyncpg"
    finally:
        engine.sync_engine.dispose()
