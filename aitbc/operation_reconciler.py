"""Operation-ledger reconciler shared by services that ledger mutations.

A periodic task that expires stale ``pending`` operation rows and purges
terminal rows past retention. Rows that cannot be safely re-driven
(``allow_adopt=False``) become ``uncertain`` and wait for operator
resolution rather than risking a double-apply.

Tunables are read per service from ``{env_prefix}_SWEEP_INTERVAL_SECONDS``
and ``{env_prefix}_RETENTION_SECONDS``.
"""

from __future__ import annotations

import asyncio
import os
from collections.abc import Callable

from .aitbc_logging import get_logger
from .operations import OperationLedger

logger = get_logger(__name__)

# Sane floors (#3098): a zero/negative retention makes purge() delete every
# terminal idempotency row; a zero/negative interval makes the sweeper a
# busy loop. Both env values and explicit constructor args are clamped.
_MIN_SWEEP_INTERVAL_SECONDS = 5
_MIN_RETENTION_SECONDS = 3600


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, str(default)))
    except (TypeError, ValueError):
        logger.warning("Invalid %s; falling back to %s", name, default)
        return default


def _clamped_at_least(name: str, value: int, minimum: int) -> int:
    if value < minimum:
        logger.warning("%s=%d below minimum %d; clamping", name, value, minimum)
        return minimum
    return value


class OperationReconciler:
    """Expire stale pending operations and purge old terminal rows."""

    def __init__(
        self,
        ledger_factory: Callable[[], OperationLedger],
        interval_seconds: int | None = None,
        retention_seconds: int | None = None,
        *,
        env_prefix: str = "OPS",
    ) -> None:
        self._ledger_factory = ledger_factory
        interval = interval_seconds if interval_seconds is not None else _env_int(f"{env_prefix}_SWEEP_INTERVAL_SECONDS", 300)
        retention = (
            retention_seconds if retention_seconds is not None else _env_int(f"{env_prefix}_RETENTION_SECONDS", 7 * 86400)
        )
        self.interval_seconds = _clamped_at_least("sweep_interval_seconds", interval, _MIN_SWEEP_INTERVAL_SECONDS)
        self.retention_seconds = _clamped_at_least("retention_seconds", retention, _MIN_RETENTION_SECONDS)
        self._task: asyncio.Task[None] | None = None

    async def start(self) -> None:
        if self._task is None:
            self._task = asyncio.create_task(self.run_forever(), name="operation-reconciler")

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None

    async def run_forever(self) -> None:
        """Sweep loop — also usable as a task-manager ``run_forever`` coroutine."""
        ledger = self._ledger_factory()
        while True:
            try:
                report = await ledger.reconcile_async()
                purged = await asyncio.to_thread(ledger.purge, self.retention_seconds)
                if report["expired_to_failed"] or report["expired_to_uncertain"] or purged:
                    logger.info("Operation reconcile: %s purged=%d", report, purged)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Operation ledger reconciliation failed")
            await asyncio.sleep(self.interval_seconds)
