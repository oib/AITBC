"""Pins for #3910 MEM-PG-DIALECT-RESIDUAL-1.

- ``aitbc.database.pooling`` factories are the shared engine path: dialect
  detection via ``make_url().get_backend_name()`` (a postgres DSN whose
  database name contains "sqlite" must not take the sqlite branch), driver
  normalization without substring replaces, postgres ssl connect_arg, and
  the #3869 sqlite pragmas.
- trading/gpu/market storage resolve through ``resolve_service_database_url``
  (DB_TYPE+DB_* win) and build engines via the shared factory — pinned via
  subprocess because the modules resolve env at import time.
- coordinator-api ``storage.db`` classifies dialect by backend name, not
  substring, and normalizes the async driver without the old
  ``sqlite:///``-inside-``sqlite+aiosqlite:///`` double-prefix bug.
"""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import text

from aitbc.database.pooling import create_async_pooled_engine, create_pooled_engine

REPO_ROOT = Path(__file__).resolve().parents[2]


# ---------------------------------------------------------------------------
# aitbc.database.pooling — the shared factory
# ---------------------------------------------------------------------------


def test_async_factory_detects_postgres_despite_sqlite_in_db_name(monkeypatch):
    """A postgres DSN with 'sqlite' in the database name is postgres, and
    the postgres branch carries the shared ssl connect_arg."""
    import aitbc.database.pooling as pooling

    sentinel = object()
    monkeypatch.setattr(pooling, "build_ssl_arg", lambda: sentinel)
    captured: dict = {}
    real_create = pooling.create_async_engine

    def _spy(url, **kwargs):
        captured.update(kwargs)
        return real_create(url, **kwargs)

    monkeypatch.setattr(pooling, "create_async_engine", _spy)

    engine = create_async_pooled_engine("postgresql://u:p@127.0.0.1:5432/sqlite_audit", echo=False)
    try:
        assert engine.dialect.name == "postgresql"
        assert engine.url.drivername == "postgresql+asyncpg"
        assert captured["connect_args"]["ssl"] is sentinel
    finally:
        engine.sync_engine.dispose()


def test_async_factory_normalizes_sync_drivers():
    """Bare sync drivers are upgraded; already-async URLs are untouched."""
    pg = create_async_pooled_engine("postgresql://u:p@h:5432/db", echo=False)
    assert pg.url.drivername == "postgresql+asyncpg"
    pg.sync_engine.dispose()

    lite = create_async_pooled_engine("sqlite:////tmp/norm.db", echo=False)
    assert lite.url.drivername == "sqlite+aiosqlite"
    lite.sync_engine.dispose()

    already = create_async_pooled_engine("sqlite+aiosqlite:////tmp/norm2.db", echo=False)
    assert already.url.drivername == "sqlite+aiosqlite"  # no double prefix
    already.sync_engine.dispose()


@pytest.mark.asyncio
async def test_async_factory_sqlite_gets_pragmas():
    """The #3869 recipe is installed by the factory itself."""
    engine = create_async_pooled_engine("sqlite:////tmp/pragmas.db", echo=False)
    try:
        async with engine.connect() as conn:
            busy = (await conn.exec_driver_sql("PRAGMA busy_timeout")).scalar()
            mode = (await conn.exec_driver_sql("PRAGMA journal_mode")).scalar()
        assert busy == 30000
        assert str(mode).lower() == "wal"
    finally:
        await engine.dispose()


def test_sync_factory_sqlite_gets_pragmas_and_pool_recycle():
    engine = create_pooled_engine("sqlite:////tmp/syncprag.db")
    try:
        assert engine.dialect.name == "sqlite"
        assert engine.pool._recycle == 3600
        with engine.connect() as conn:
            assert conn.execute(text("PRAGMA busy_timeout")).scalar() == 30000
    finally:
        engine.dispose()


# ---------------------------------------------------------------------------
# Service storage modules — resolution + factory routing (subprocess pins:
# the modules read env at import time).
# ---------------------------------------------------------------------------

_SERVICE_PYTHONPATH = ".:apps/trading/src:apps/gpu/src:apps/market/src"


def _service_probe(code: str, extra_env: dict[str, str]) -> str:
    env = dict(os.environ)
    env["PYTHONPATH"] = _SERVICE_PYTHONPATH
    env["AITBC_DATA_DIR"] = tempfile.mkdtemp(prefix="m3910-svc-")
    for var in (
        "DATABASE_URL",
        "DB_TYPE",
        "DB_HOST",
        "DB_PORT",
        "DB_NAME",
        "DB_USER",
        "DB_PASS",
        "MARKET_DATABASE_URL",
        "MARKETPLACE_DATABASE_URL",
    ):
        env.pop(var, None)
    env.update(extra_env)
    result = subprocess.run(
        [sys.executable, "-c", code],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, f"probe failed:\n{result.stderr[-2000:]}"
    return result.stdout.strip()


@pytest.mark.parametrize("module", ["trading_service.storage", "gpu_service.storage", "market_service.storage"])
def test_service_default_is_sqlite_aiosqlite(module):
    out = _service_probe(f"import {module} as s; print(s.engine.url.drivername)", {})
    assert out == "sqlite+aiosqlite"


def test_gpu_honors_db_type_postgres():
    """#3910 core bug: gpu ignored DB_TYPE+DB_* entirely — a pg deployment
    was silently served by sqlite while siblings went to Postgres."""
    out = _service_probe(
        "import gpu_service.storage as s; print(s.engine.url.drivername)",
        {"DB_TYPE": "postgresql", "DB_HOST": "127.0.0.1", "DB_NAME": "aitbc_gpu", "DB_USER": "u", "DB_PASS": "p"},
    )
    assert out == "postgresql+asyncpg"


def test_trading_honors_db_type_postgres():
    out = _service_probe(
        "import trading_service.storage as s; print(s.engine.url.drivername)",
        {"DB_TYPE": "postgresql", "DB_HOST": "127.0.0.1", "DB_NAME": "aitbc_trading", "DB_USER": "u", "DB_PASS": "p"},
    )
    assert out == "postgresql+asyncpg"


def test_market_database_url_override_wins():
    """MARKET_DATABASE_URL stays the service-specific override, ahead of
    the shared resolver chain."""
    out = _service_probe(
        "import market_service.storage as s; print(s.engine.url.drivername)",
        {"MARKET_DATABASE_URL": "postgresql+asyncpg://u:p@127.0.0.1:5432/aitbc_market"},
    )
    assert out == "postgresql+asyncpg"


def test_market_falls_back_to_resolver():
    out = _service_probe(
        "import market_service.storage as s; print(s.engine.url.drivername)",
        {"DB_TYPE": "postgresql", "DB_HOST": "127.0.0.1", "DB_NAME": "aitbc_market", "DB_USER": "u", "DB_PASS": "p"},
    )
    assert out == "postgresql+asyncpg"


# ---------------------------------------------------------------------------
# coordinator-api storage.db — backend-name classification + driver fix
# ---------------------------------------------------------------------------


def _coord_db():
    from coordinator_api.storage import db as db_mod

    return db_mod


def _fake_settings(database_url: str) -> SimpleNamespace:
    return SimpleNamespace(
        database=SimpleNamespace(effective_url=database_url),
        db_echo=False,
        db_pool_pre_ping=True,
        db_pool_size=10,
        db_max_overflow=20,
        db_pool_recycle=3600,
    )


@pytest.fixture
def _coord_engine_reset(monkeypatch):
    db_mod = _coord_db()
    monkeypatch.setattr(db_mod, "_engine", None)
    monkeypatch.setattr(db_mod, "_async_engine", None)
    yield db_mod
    db_mod._engine = None
    db_mod._async_engine = None


def test_coord_async_engine_normalizes_already_async_sqlite(_coord_engine_reset, monkeypatch):
    """Old code substring-replaced 'sqlite:///' inside 'sqlite+aiosqlite:///'
    producing 'sqlite+aiosqlite+aiosqlite:///' — engine creation blew up."""
    db_mod = _coord_engine_reset
    monkeypatch.setattr(db_mod, "settings", _fake_settings("sqlite+aiosqlite:////tmp/coord-async.db"))

    async def _run():
        engine = await db_mod.get_async_engine()
        return engine.url.drivername

    import asyncio

    drivername = asyncio.run(_run())
    assert drivername == "sqlite+aiosqlite"


def test_coord_pg_dsn_with_sqlite_in_name_not_misclassified(_coord_engine_reset, monkeypatch):
    """'sqlite' inside a postgres database name must not select the sqlite
    branch (connect_args/pool shape differ between branches)."""
    db_mod = _coord_engine_reset
    monkeypatch.setattr(db_mod, "settings", _fake_settings("postgresql://u:p@127.0.0.1:5432/sqlite_audit"))

    engine = db_mod.get_engine()
    assert engine.dialect.name == "postgresql"
    # Postgres branch passes settings.db_max_overflow (20); the sqlite
    # branch hardcodes 10 — the pool shape proves which branch ran.
    assert engine.pool._max_overflow == 20


def test_coord_async_engine_normalizes_pg_driver(_coord_engine_reset, monkeypatch):
    db_mod = _coord_engine_reset
    monkeypatch.setattr(db_mod, "settings", _fake_settings("postgresql://u:p@127.0.0.1:5432/coord"))

    import asyncio

    engine = asyncio.run(db_mod.get_async_engine())
    assert engine.url.drivername == "postgresql+asyncpg"
