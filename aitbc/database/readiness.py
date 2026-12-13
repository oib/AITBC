"""Boot-time database readiness probes (#4615).

``postgresql@<version>-<cluster>`` is ``Type=forking``: systemd marks the unit
active as soon as ``pg_ctlcluster`` returns, which can be well before the
postmaster accepts connections (crash recovery, WAL replay, a slow first
start). AITBC units order ``After=postgresql.service`` — and the Debian
meta-unit itself orders after the concrete cluster unit — so ordering alone
cannot close this window: by the time dependents start, the cluster is
already "started" while ``SELECT 1`` still fails with ``the database system
is starting up`` / ``... is in recovery mode``.

Services that touch the database during startup (schema heals, alembic
``ExecStartPre``, mempool table init) therefore probe until Postgres accepts
connections instead of crash-looping on the first connect. The probe is a
no-op for non-PostgreSQL dialects so SQLite/dev deployments are untouched.

Bounded by ``AITBC_DB_READY_TIMEOUT`` seconds (default 300): on expiry the
last error propagates and the caller's normal restart policy retries, so a
permanently-down database still fails loudly rather than hanging forever.
"""

from __future__ import annotations

import asyncio
import os
import time
from typing import TYPE_CHECKING, Any

from sqlalchemy import text

from aitbc.aitbc_logging import get_logger

if TYPE_CHECKING:
    from sqlalchemy.engine import Engine
    from sqlalchemy.ext.asyncio import AsyncEngine

logger = get_logger(__name__)

_DEFAULT_TIMEOUT_SECONDS = 300.0
_DEFAULT_INTERVAL_SECONDS = 1.0


def _timeout_seconds(timeout: float | None) -> float:
    if timeout is not None:
        return timeout
    raw = os.getenv("AITBC_DB_READY_TIMEOUT", "")
    try:
        return float(raw) if raw else _DEFAULT_TIMEOUT_SECONDS
    except ValueError:
        return _DEFAULT_TIMEOUT_SECONDS


def _dialect_name(engine: Any) -> str:
    dialect = getattr(engine, "dialect", None)
    if dialect is None:
        dialect = getattr(getattr(engine, "sync_engine", None), "dialect", None)
    return getattr(dialect, "name", "") or ""


def _log_retry(service: str, attempt: int, exc: BaseException, interval: float) -> None:
    logger.info(
        "%s database not ready (attempt %d): %s — retrying in %.1fs",
        service,
        attempt,
        exc,
        interval,
    )


def wait_for_database_ready(
    engine: Engine,
    *,
    timeout: float | None = None,
    interval: float = _DEFAULT_INTERVAL_SECONDS,
    service: str = "database",
) -> None:
    """Block until ``engine`` answers ``SELECT 1`` (PostgreSQL only).

    Used by synchronous startup paths — alembic ``env.py`` online mode and
    the blockchain mempool's ``DatabaseMempool`` init. Returns immediately
    for non-PostgreSQL dialects.
    """
    if _dialect_name(engine) != "postgresql":
        return
    deadline = time.monotonic() + _timeout_seconds(timeout)
    attempt = 0
    while True:
        attempt += 1
        try:
            with engine.connect() as conn:
                conn.execute(text("SELECT 1"))
            if attempt > 1:
                logger.info("%s database ready after %d attempt(s)", service, attempt)
            return
        except Exception as exc:
            if time.monotonic() >= deadline:
                raise
            _log_retry(service, attempt, exc, interval)
            time.sleep(interval)


async def wait_for_database_ready_async(
    engine: AsyncEngine,
    *,
    timeout: float | None = None,
    interval: float = _DEFAULT_INTERVAL_SECONDS,
    service: str = "database",
) -> None:
    """Await until ``engine`` answers ``SELECT 1`` (PostgreSQL only).

    Async counterpart of :func:`wait_for_database_ready` for FastAPI
    lifespan/startup paths. Returns immediately for non-PostgreSQL dialects.
    """
    if _dialect_name(engine) != "postgresql":
        return
    deadline = time.monotonic() + _timeout_seconds(timeout)
    attempt = 0
    while True:
        attempt += 1
        try:
            async with engine.connect() as conn:
                await conn.execute(text("SELECT 1"))
            if attempt > 1:
                logger.info("%s database ready after %d attempt(s)", service, attempt)
            return
        except Exception as exc:
            if time.monotonic() >= deadline:
                raise
            _log_retry(service, attempt, exc, interval)
            await asyncio.sleep(interval)
