"""#5196 AUDIT-WALLET-RESTORE-WINDOW-LATE-START-1 — the restore window's
endpoints must be taken once when the service starts, before it accepts
quotes.

Pre-fix both endpoints freeze at first USE — the first lock's evaluation —
which fails in both directions:

1. plain restart, nothing restored: the first sale is held and never paid
   by itself (the watermark is the customer's own quote, "service start"
   is the lock's arrival — the seal lies between them by definition);
2. restore + one new quote before the first measurement: the quote becomes
   the "last write of the backup" and the protection switches off — the
   restored sale pays again.

The pins below NEVER set the endpoint values by hand: they invoke the
production freeze seam the way the service does (a no-op pre-fix, which is
exactly what makes the pre-fix matrix semantic — the lazy first-use path
then produces the defect by itself).
"""

from __future__ import annotations

import sqlite3
import time
from datetime import UTC, datetime, timedelta

import pytest

from test_restore_window_5092 import _drive_lock
from test_restore_window_5092 import sell_env as _imported_sell_env
from test_sell_escrow_monitor import _insert_quote

# pytest registers a fixture under its module-attribute name — rebind so
# it collects here (the house pattern; a plain import is ruff F811).
sell_env = _imported_sell_env
from wallet_app.bridge import bridge_restore_window as brw
from wallet_app.bridge import sell_escrow_monitor as sellmon
from wallet_app.bridge.bridge_db import get_sell_lock_by_ait_tx_hash

LOCK = "0x" + "aa" * 32


def _freeze_as_the_service_would() -> None:
    """The production startup seam, invoked exactly as lifespan invokes it.
    Pre-fix the function does not exist and this is a no-op — the lazy
    first-use evaluation then produces the defect by itself, which is what
    makes the pre-fix matrix semantic rather than arity noise."""
    brw.reset_for_tests()
    freeze = getattr(brw, "freeze_restore_window", None)
    if freeze is not None:
        freeze()


def _age_newest_row(hours: float) -> None:
    """Push every row's created_at backwards — the shape of a restored
    backup whose newest write is ``hours`` old."""
    from wallet_app.bridge.bridge_db import _connect_db

    stamp = (datetime.now(UTC) - timedelta(hours=hours)).isoformat()
    conn = _connect_db()
    for table in ("bridge_sell_locks", "bridge_sell_quotes", "exchange_settlements", "eth_withdrawals", "eth_deposits"):
        try:
            conn.execute(f"UPDATE {table} SET created_at = ?", (stamp,))  # nosec B608
        except sqlite3.Error:
            pass
    conn.commit()
    conn.close()


def _script_naive_lock_block(monkeypatch, seal_dt: datetime) -> None:
    """The lock block's chain timestamp in the exact wire shape the node
    serves — UTC wall time, no zone (#5195's wire contract, composed)."""

    async def _block(height: int):
        return {"height": height, "hash": "0x" + "bb" * 32, "timestamp": seal_dt.replace(tzinfo=None).isoformat()}

    monkeypatch.setattr(sellmon, "_fetch_block_by_height", _block)


@pytest.mark.asyncio
async def test_p1_plain_restart_first_sale_not_held(sell_env, monkeypatch):
    """The auditor's case 1 verbatim: a plain restart, nothing restored.
    The ledger has one old row (the pre-restart write); the service starts
    (freeze); the customer takes a quote and the lock seals AFTER the
    start. Truth: normal processing — nothing sealed after the service
    start can have been paid by a dead timeline. Pre-fix the watermark is
    the customer's own quote and the start is the lock's arrival, so the
    seal lies inside the 'window' by construction and the sale is held."""
    _insert_quote()  # the pre-restart ledger write
    _age_newest_row(hours=2)  # it is not fresh — a real restart's ledger
    _freeze_as_the_service_would()  # the service starts
    time.sleep(0.05)  # the start strictly precedes what follows
    quote_id = _insert_quote()  # the customer's quote, written after startup
    # real time separation: pre-fix the lazy watermark IS this quote's
    # created_at, and the inside-window verdict is a sub-millisecond race
    # without a pause between the write and the seal (found the hard way —
    # the pin's pre-fix verdict flipped on a fast machine).
    time.sleep(0.3)
    seal = datetime.now(UTC)  # sealed after the start, in the wire shape
    _script_naive_lock_block(monkeypatch, seal)
    await _drive_lock(sell_env, quote_id)
    row = get_sell_lock_by_ait_tx_hash(LOCK)
    assert row is not None, "the lock must still be ledgered"
    assert row["status"] != "needs_review_sweep" and "restore-window" not in (row.get("error") or ""), (
        f"a sale sealed after the service start must never be window-held, got {row['status']}: {row.get('error')!r}"
    )


@pytest.mark.asyncio
async def test_p2_restore_plus_new_quote_still_holds(sell_env, monkeypatch):
    """The auditor's case 2 verbatim: a real restore, then one new quote
    before the first window measurement. The sale was sealed between the
    backup's last write (2h ago) and the service start — 10 minutes ago.
    Truth: machine-terminal hold, whatever arrived first. Pre-fix the new
    quote becomes the watermark, the window jumps past the sale, and the
    protection is off — the restore double-pay."""
    _insert_quote()  # rows exist in the backup
    _age_newest_row(hours=2)  # the backup's last write is 2h old
    _freeze_as_the_service_would()  # the service starts — the window is measured NOW
    time.sleep(0.05)
    quote_id = _insert_quote()  # the protection-killer: one new quote before any lock arrives
    seal = datetime.now(UTC) - timedelta(minutes=10)  # sealed inside the true window
    _script_naive_lock_block(monkeypatch, seal)
    await _drive_lock(sell_env, quote_id, polls=2)
    row = get_sell_lock_by_ait_tx_hash(LOCK)
    assert row is not None
    assert row["status"] == "needs_review_sweep", (
        f"a sale sealed inside the restore window must hold even when a new quote preceded it, got {row['status']}"
    )
    assert "restore-window" in (row.get("error") or ""), (
        f"the hold must come from the restore-window check: {row.get('error')!r}"
    )
    assert sell_env["eth_sends"] == [], f"the restored sale paid again: {sell_env['eth_sends']}"


def test_p3_freeze_is_idempotent_and_startup_shaped(sell_env):
    """The freeze contract itself: evaluating at freeze time, immune to
    later writes — the properties the two behavior pins compose. This one
    reads the endpoints because it pins the primitive, not the behavior."""
    _insert_quote()
    _age_newest_row(hours=2)
    _freeze_as_the_service_would()
    freeze = getattr(brw, "freeze_restore_window", None)
    if freeze is None:
        pytest.fail("freeze_restore_window missing — pre-fix shape")
    watermark_at_freeze = brw.ledger_watermark_ts()
    start_at_freeze = brw.service_start_ts()
    assert watermark_at_freeze is not None
    assert abs(start_at_freeze - time.time()) < 30, "the service start is the freeze time, not first-use"
    # a later write does not move either endpoint
    _insert_quote()
    freeze()  # idempotent — a second freeze changes nothing
    assert brw.ledger_watermark_ts() == watermark_at_freeze, "the watermark must not follow post-startup writes"
    assert brw.service_start_ts() == start_at_freeze, "the start is frozen"


@pytest.mark.asyncio
async def test_p4_window_lock_still_held_after_freeze(sell_env, monkeypatch):
    """Both-ways control: the protection itself is intact — a sale sealed
    inside the true window is still held when no new quote confuses the
    measurement (the auditor's control row)."""
    _insert_quote()
    _age_newest_row(hours=2)
    _freeze_as_the_service_would()
    time.sleep(0.05)
    seal = datetime.now(UTC) - timedelta(minutes=10)  # inside [watermark, start]
    _script_naive_lock_block(monkeypatch, seal)
    quote_id = _insert_quote()
    await _drive_lock(sell_env, quote_id, polls=2)
    row = get_sell_lock_by_ait_tx_hash(LOCK)
    assert row is not None
    assert row["status"] == "needs_review_sweep" and "restore-window" in (row.get("error") or ""), (
        f"a true window lock must hold post-fix exactly as pre-fix, got {row['status']}: {row.get('error')!r}"
    )
    assert sell_env["eth_sends"] == []


def test_p5_lifespan_wires_the_freeze():
    """Implementation pin: the production wiring the auditor's "taken once
    when the service starts" requires. The behavior pins above invoke the
    freeze seam directly; this one binds the integration — lifespan must
    call it, or none of the production behavior exists. (The full lifespan
    is not unit-drivable — init_db + monitor fan-out — so this pins the
    wiring at source level; mutation-carried.)"""
    import inspect

    from wallet_app import main as wallet_main

    src = inspect.getsource(wallet_main.lifespan)
    import re

    assert re.search(r"^\s+freeze_restore_window\(\)", src, re.MULTILINE), (
        "lifespan must invoke the freeze before serving — the bare call, not merely the import"
    )
