"""#5092 startup-window catch-all — the restore detector's conservative
backstop for the scan gates' heuristic gaps.

The per-lane scan gates (cases 1/2/3/4/5/7) resolve most restore ambiguity
automatically from chain truth, but they are heuristic: recipient+amount
evidence misses when prices drifted between the original payment and the
restored re-execution, and exact-reference evidence only exists where the
original timeline wrote it. For a lock sealed in the narrow window between
the restored ledger's last write and this service start, chain truth is
genuinely undecidable in the general case: the original timeline may have
paid (perhaps with a drifted amount the scan cannot match), may have been
mid-flight when the service died, or may never have seen the lock at all.
The auditor's direction: such locks go to review instead of paying by
themselves — and a window lock with an unknown quote is held, never
refunded.

The window primitive:

- ``ledger watermark``: the newest ``created_at`` across the row-bearing
  bridge tables, frozen at first evaluation. Post-restore this is the
  backup's write horizon; in normal operation it is moments before the
  restart. ``created_at`` under-counts updates slightly, which only widens
  the window — the conservative direction.
- ``service start``: the first evaluation time of this process, frozen.
- A chain-seal time inside ``[watermark, start]`` makes the lock
  window-suspect. In normal operation the window is the downtime gap and
  almost always empty of locks; post-restore it exactly covers the
  ambiguous population. Over-holding on plain restarts is the deliberate
  price — review resolution is cheap, a double payment is not.

Both values freeze at first use because the window is a property of the
startup event: once the service runs, its own writes advance the real
ledger past any restore boundary, and nothing sealed after startup can
have been paid by a dead timeline.

An empty ledger (fresh install) has no watermark and no window — nothing
could have been restored away.
"""

from __future__ import annotations

import sqlite3
import time

from aitbc.aitbc_logging import get_logger
from wallet_app.utc_time import parse_stored

from .bridge_db import _connect_db

logger = get_logger(__name__)

# Row-bearing tables whose created_at stamps approximate the ledger's last
# write. Scan cursors are heights, not times; monitor-state rows update in
# place. Missing tables (lane never bootstrapped here) are skipped.
_WATERMARK_TABLES = (
    "bridge_sell_locks",
    "bridge_sell_quotes",
    "exchange_settlements",
    "eth_withdrawals",
    "eth_deposits",
)

# Frozen-at-first-use window endpoints (epoch seconds). Tests drive the
# window by setting these directly or monkeypatching the accessors.
_SERVICE_START_TS: float | None = None
_WATERMARK_TS: float | None = None
_WATERMARK_EVALUATED = False


def service_start_ts() -> float:
    """Epoch seconds of this process's first window evaluation, frozen."""
    global _SERVICE_START_TS
    if _SERVICE_START_TS is None:
        _SERVICE_START_TS = time.time()
    return _SERVICE_START_TS


def _table_watermark(conn: sqlite3.Connection, table: str) -> float | None:
    try:
        # table names are the fixed module constant above, never input
        rows = conn.execute(f"SELECT created_at FROM {table}").fetchall()  # nosec B608
    except sqlite3.Error:
        return None  # table absent or unreadable — contributes nothing
    best = None
    for (raw,) in rows:
        if not raw:
            continue
        try:
            ts = parse_stored(str(raw)).timestamp()
        except (TypeError, ValueError):
            continue  # unparseable stamp — never evidence of anything
        if best is None or ts > best:
            best = ts
    return best


def ledger_watermark_ts() -> float | None:
    """Epoch seconds of the ledger's newest row creation, frozen at first
    evaluation; None when every row-bearing table is empty or absent
    (fresh install — no restore boundary exists). Python-side max rather
    than SQL MAX because stored stamps mix ISO-T and space-separated
    formats, whose lexical ordering is not time ordering.
    """
    global _WATERMARK_TS, _WATERMARK_EVALUATED
    if _WATERMARK_EVALUATED:
        return _WATERMARK_TS
    _WATERMARK_EVALUATED = True
    best = None
    try:
        conn = _connect_db()
    except sqlite3.Error:
        logger.error("restore-window watermark: ledger unreadable — no window evaluation this run")
        return None
    for table in _WATERMARK_TABLES:
        ts = _table_watermark(conn, table)
        if ts is not None and (best is None or ts > best):
            best = ts
    _WATERMARK_TS = best
    return _WATERMARK_TS


def freeze_restore_window() -> None:
    """Measure both window endpoints once, at service startup (#5196).

    The window is a property of the startup event, but evaluating it lazily
    at first use measures it at the wrong moment in both directions: the
    watermark then follows rows written after startup (a new quote becomes
    the "last write of the backup" and switches the protection off), and
    the service start becomes the first lock's arrival (so the first sale
    after every plain restart is born inside the window and held). The
    service calls this before it accepts quotes — wallet-app lifespan —
    making the endpoints what the startup event actually was. Idempotent:
    the endpoints are frozen, a second call changes nothing. The lazy
    first-use path below remains as a backstop for entrypoints that never
    freeze (tests, one-shot tools) — in production the freeze always wins
    the race.
    """
    service_start_ts()
    ledger_watermark_ts()


def in_restore_window(seal_ts: float) -> bool:
    """True when a chain-seal time falls inside the startup window — the
    population the auditor holds for review instead of auto-paying."""
    watermark = ledger_watermark_ts()
    if watermark is None:
        return False  # empty ledger — nothing restorable, no window
    return watermark <= seal_ts <= service_start_ts()


def reset_for_tests() -> None:
    """Test seam: unfreeze both endpoints. Production never calls this —
    the window is a startup property by design."""
    global _SERVICE_START_TS, _WATERMARK_TS, _WATERMARK_EVALUATED
    _SERVICE_START_TS = None
    _WATERMARK_TS = None
    _WATERMARK_EVALUATED = False
