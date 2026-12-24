"""#5195 AUDIT-WALLET-BLOCK-TIME-READ-AS-LOCAL-1 — block times must be read
as UTC whatever the host zone.

The node serves block timestamps zoneless (``block.timestamp.isoformat()``
after the SQLite round-trip drops the tzinfo) — and they are UTC.
``parse_stored`` reads a naive stamp as host-local, which is correct for
the legacy ledger rows it was written for and wrong for block times: on a
Europe/Vienna hub every block looks one hour older than it is (two in
summer). Two protections use that time:

- quote expiry (#3360) — a sale locked up to an hour after its quote ran
  out is paid at the stale rate (live exploit, money);
- the #5092 restore window — sales sealed in the first hour after the
  backup's last write are not recognised as may-already-be-paid (double
  payment on the restore path).

The repo's pre-existing tests all hand the block AWARE timestamps, which
is not what the node sends — the pins below drive both protections with
the naive wire shape on a host zone other than UTC.
"""

from __future__ import annotations

import os
import time
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from test_sell_escrow_monitor import (
    SHOP_AIT,
    _insert_quote,
)
from wallet_app.bridge import sell_escrow_monitor as sellmon
from wallet_app.bridge.bridge_db import (
    get_sell_lock_by_ait_tx_hash,
    get_sell_quote,
    insert_sell_lock,
)

# Reuse the restore-window file's harness wholesale — same environment,
# same chain stubs. pytest registers a fixture under its module-attribute
# name: rebind the imported fixture so it collects under its own name here
# (the house pattern — a plain import collides with the test parameters
# for ruff F811).
from test_restore_window_5092 import _drive_lock, _pin_window
from test_restore_window_5092 import sell_env as _imported_sell_env

sell_env = _imported_sell_env

LOCK = "0x" + "aa" * 32


@pytest.fixture
def vienna_tz(monkeypatch):
    """Run the test as if the host were Europe/Vienna — hub's real zone.
    Process-global, restored after; the established house pattern
    (test_bridge_float_route)."""
    old = os.environ.get("TZ")
    monkeypatch.setenv("TZ", "Europe/Vienna")
    time.tzset()
    yield
    if old is None:
        monkeypatch.delenv("TZ", raising=False)
    else:
        monkeypatch.setenv("TZ", old)
    time.tzset()


def _naive_wire(dt: datetime) -> str:
    """The exact shape the node serves: UTC wall time, no zone suffix."""
    return dt.replace(tzinfo=None).isoformat()


def _expired_quote_and_lock():
    """Mirror of the #3360 harness: quote expired 1h ago; lock row at
    height 500."""
    from wallet_app.bridge import bridge_db as db

    quote_id = _insert_quote()
    past = (datetime.now(UTC) - timedelta(hours=1)).isoformat()
    conn = db._connect_db()
    conn.execute("UPDATE bridge_sell_quotes SET expires_at = ? WHERE id = ?", (past, quote_id))
    conn.commit()
    conn.close()
    txh = "0x" + "f1" * 32
    insert_sell_lock(
        ait_tx_hash=txh,
        shop_ait_address=SHOP_AIT,
        amount_ait=Decimal("10"),
        quote_id=quote_id,
        status="locked",
        locked_height=500,
        lock_block_hash="0x" + "bb" * 32,
    )
    return quote_id, get_sell_lock_by_ait_tx_hash(txh), get_sell_quote(quote_id), txh


@pytest.mark.asyncio
async def test_p1_naive_seal_after_expiry_requotes_on_vienna(sell_env, monkeypatch, vienna_tz):
    """The auditor's live exploit verbatim: quote expired 1h ago, lock
    sealed 30min ago — genuinely 30min AFTER expiry — and the block time
    arrives zoneless as the node really sends it. Truth: re-quote at the
    live rate. Pre-fix on Vienna the seal is read one hour older than it
    is, appears to precede the expiry, and the sale keeps the stale quote
    rate."""
    from wallet_app.bridge import sell_escrow_settlement as settlement

    quote_id, row, quote, txh = _expired_quote_and_lock()
    seal_naive = _naive_wire(datetime.now(UTC) - timedelta(minutes=30))

    async def _block(height):
        return {"height": height, "hash": "0x" + "bb" * 32, "timestamp": seal_naive}

    async def _recompute(ait):
        return {"eth_amount": Decimal("0.5")}

    monkeypatch.setattr(settlement, "_fetch_block_by_height", _block)
    monkeypatch.setattr(settlement, "compute_sell_quote", _recompute)
    out = await sellmon._price_lock_eth_amount(None, row, quote, quote_id)
    row2 = get_sell_lock_by_ait_tx_hash(txh)
    assert out == Decimal("0.5"), (
        f"a lock sealed 30min after expiry must re-quote at the live rate, got {out} "
        f"(the stale quote rate is {quote['eth_amount']})"
    )
    assert row2["requoted"] == 1, "the lock must be marked requoted"
    assert get_sell_quote(quote_id)["status"] == "expired"


@pytest.mark.asyncio
async def test_p2_naive_seal_before_expiry_keeps_quote_on_vienna(sell_env, monkeypatch, vienna_tz):
    """Both-ways control: sealed 2h ago — before the 1h-ago expiry — same
    naive wire shape. The quoted rate must survive on any host zone."""
    from wallet_app.bridge import sell_escrow_settlement as settlement

    quote_id, row, quote, txh = _expired_quote_and_lock()
    seal_naive = _naive_wire(datetime.now(UTC) - timedelta(hours=2))

    async def _block(height):
        return {"height": height, "hash": "0x" + "bb" * 32, "timestamp": seal_naive}

    monkeypatch.setattr(settlement, "_fetch_block_by_height", _block)
    out = await sellmon._price_lock_eth_amount(None, row, quote, quote_id)
    assert out == Decimal(str(quote["eth_amount"]))
    row2 = get_sell_lock_by_ait_tx_hash(txh)
    assert not row2["requoted"]
    assert get_sell_quote(quote_id)["status"] == "locked"


@pytest.mark.asyncio
async def test_p3_window_lock_naive_seal_held_on_vienna(sell_env, monkeypatch, vienna_tz):
    """The restore-window protection with the real wire shape: the lock
    seals inside the startup window, chain time served zoneless. Truth:
    machine-terminal hold. Pre-fix on Vienna the seal reads an hour older
    than it is — before the watermark — and the window misses the exact
    population it exists to catch (the auditor's restore double-pay)."""
    quote_id = _insert_quote()  # watermark = now
    _pin_window(start_offset=3600)  # startup one hour out — now is inside the window
    seal_naive = _naive_wire(datetime.now(UTC) + timedelta(seconds=60))

    async def _block(height):
        return {"height": height, "hash": "0x" + "bb" * 32, "timestamp": seal_naive}

    monkeypatch.setattr(sellmon, "_fetch_block_by_height", _block)
    await _drive_lock(sell_env, quote_id, polls=3)
    row = get_sell_lock_by_ait_tx_hash(LOCK)
    assert row is not None, "the lock must still be ledgered — review rows are the record"
    assert row["status"] == "needs_review_sweep", (
        f"a window lock must hold machine-terminal whatever the host zone, got {row['status']}"
    )
    assert "restore-window" in (row.get("error") or ""), (
        f"the hold must come from the restore-window check, not a scan-gate artifact: {row.get('error')!r}"
    )
    assert sell_env["eth_sends"] == [], f"window lock paid by itself: {sell_env['eth_sends']}"


@pytest.mark.asyncio
async def test_p4_pre_window_naive_seal_not_held_on_vienna(sell_env, monkeypatch, vienna_tz):
    """Both-ways control: sealed long before the watermark in the naive
    wire shape — outside the window on any zone, normal processing."""
    quote_id = _insert_quote()
    _pin_window(start_offset=3600)
    seal_naive = _naive_wire(datetime.now(UTC) - timedelta(hours=2))

    async def _block(height):
        return {"height": height, "hash": "0x" + "bb" * 32, "timestamp": seal_naive}

    monkeypatch.setattr(sellmon, "_fetch_block_by_height", _block)
    await _drive_lock(sell_env, quote_id)
    row = get_sell_lock_by_ait_tx_hash(LOCK)
    assert row is not None and row["status"] != "needs_review_sweep", (
        f"a pre-window lock must not be window-held, got {row and row['status']}"
    )


def test_p5_legacy_rows_keep_host_local_reading(vienna_tz):
    """The deliberate split, pinned: ``parse_stored`` is unchanged for the
    legacy ledger rows it was written for — naive means host-local there.
    On Vienna a naive stamp reads one hour ahead of the same stamp read as
    UTC; the legacy semantic must not move."""
    from wallet_app.utc_time import parse_stored

    parsed = parse_stored("2026-01-02T03:04:05")
    as_local = datetime(2026, 1, 2, 3, 4, 5).astimezone()
    assert parsed == as_local, "legacy ledger rows keep their pre-#1575 meaning"


def test_p6_aware_block_times_unaffected(vienna_tz):
    """Control: a block time that DOES carry its zone (a future node that
    serializes aware) is converted correctly on any host — the fix must
    not regress the aware path."""
    from wallet_app.utc_time import parse_stored

    aware = "2026-01-02T04:04:05+01:00"
    parsed = parse_stored(aware)
    assert parsed.replace(tzinfo=None) == datetime(2026, 1, 2, 3, 4, 5)
