"""#5092 AUDIT-WALLET-RESTORED-LEDGER-PAYS-AGAIN-1 — startup-window
catch-all (the auditor's closing direction).

The auditor's direction verbatim: "Locks sealed after the ledger's last
write and before this service start should go to review instead of paying
by themselves. In that window a lock with an unknown quote should be held,
not refunded." The scan gates resolve most restore ambiguity from chain
truth, but they are heuristic — pricing drift can take a real payment out
of the exact recipient+amount shape, and the original timeline's payment
may have been mid-flight when the service died. For locks sealed inside
the startup window the payment status is genuinely undecidable, so they
are born into operator review: machine-terminal, never auto-paid, never
auto-refunded.

Harness: the sell-monitor harness; the window endpoints are positioned by
pinning the service-start seam and scripting the lock block's chain
timestamp — the watermark derives honestly from the rows the test inserts.
"""

from __future__ import annotations

import json
import sqlite3
import time
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from unittest.mock import patch

import pytest

from test_sell_escrow_monitor import (
    TEST_ESCROW_KEY,
    TEST_ETH_ADDRESS,
    TEST_ETH_PRIVATE_KEY,
    TEST_TREASURY,
    _escrow_address,
    _insert_quote,
    _install_chain_stubs,
    _lock_tx,
)
from wallet_app.bridge import bridge_restore_window as brw
from wallet_app.bridge import bridge_withdraw_monitor as wdm
from wallet_app.bridge import sell_escrow_monitor as sellmon
from wallet_app.bridge.bridge_db import get_sell_lock_by_ait_tx_hash, init_db

LOCK = "0x" + "aa" * 32


@pytest.fixture
def sell_env(tmp_path, monkeypatch):
    """Mirror of the sell-monitor harness environment (the established
    per-file mirror pattern)."""
    from aitbc.security.encryption import encrypt_value

    db_path = tmp_path / "bridge.db"
    escrow = _escrow_address()
    wallet_file = tmp_path / "escrow.json"
    password = "test-escrow-pass"
    wallet_file.write_text(json.dumps({"address": escrow, "private_key": encrypt_value(TEST_ESCROW_KEY, password)}))
    wallet_file.chmod(0o600)
    cred_dir = tmp_path / "creds"
    cred_dir.mkdir()
    (cred_dir / "sell-escrow-pass").write_text(password + "\n")

    monkeypatch.setenv("AIT_SELL_ESCROW", escrow)
    monkeypatch.setenv("SELL_ESCROW_WALLET_PATH", str(wallet_file))
    monkeypatch.delenv("SELL_ESCROW_CREDENTIAL_FILE", raising=False)
    monkeypatch.setenv("CREDENTIALS_DIRECTORY", str(cred_dir))
    monkeypatch.setenv("SELL_TREASURY_ADDRESS", TEST_TREASURY)
    monkeypatch.setenv("SELL_ESCROW_ENABLED", "true")
    monkeypatch.setenv("BLOCKCHAIN_MODE", "hub")
    monkeypatch.setenv("AIT_USD_FIXED_PRICE", "0.28")
    monkeypatch.setenv("CHAIN_ID", "ait-testnet")
    monkeypatch.setenv("BLOCKCHAIN_RPC_URL", "http://localhost:0")
    monkeypatch.delenv("SELL_ESCROW_FUNDING_SOURCES", raising=False)
    monkeypatch.delenv("SELL_MAX_ETH_PER_TX", raising=False)
    monkeypatch.delenv("SELL_MAX_ETH_PER_DAY", raising=False)
    monkeypatch.delenv("SELL_RELEASE_DEADLINE", raising=False)
    monkeypatch.delenv("SELL_LOCK_ORPHAN_BLOCKS", raising=False)
    monkeypatch.delenv("ETH_WITHDRAW_MIN_RESERVE", raising=False)

    monkeypatch.setattr(wdm, "BRIDGE_ENABLED", True)
    monkeypatch.setattr(wdm, "ETH_WALLET_ADDRESS", TEST_ETH_ADDRESS)
    monkeypatch.setattr(wdm, "ETH_WALLET_PRIVATE_KEY", TEST_ETH_PRIVATE_KEY)
    monkeypatch.setattr(wdm, "BRIDGE_ADMIN_PRIVATE_KEY", "")
    monkeypatch.setattr(wdm, "ETH_WITHDRAW_GAS", "")
    monkeypatch.setattr(wdm, "BLOCKCHAIN_RPC_URL", "http://localhost:0")

    state = {
        "eth_sends": [],
        "ait_sends": [],
        "escrow_nonce": 0,
        "escrow_balance": Decimal("1000"),
        "chain_height": 1000,
        "receipts": {},
        "nonces": {"latest": 0, "pending": 0},
        "eth_blocks": {},
    }
    _install_chain_stubs(monkeypatch, state)
    with patch("wallet_app.bridge.bridge_db.DB_PATH", str(db_path)):
        init_db()
        state["escrow"] = escrow
        yield state


def _pin_window(start_offset: float) -> None:
    """Position the service start relative to now; the watermark derives
    honestly from the rows the test inserts. Direct endpoint writes are the
    documented seam — the endpoints freeze per process in production, so
    tests must place them."""
    brw.reset_for_tests()
    brw._SERVICE_START_TS = time.time() + start_offset


def _script_lock_block(monkeypatch, seal_dt: datetime | None):
    """The lock block's chain timestamp — the seal-time reference the
    window check reads (both module copies, the harness pattern)."""

    async def _block(height: int):
        if seal_dt is None:
            return None
        return {"height": height, "hash": "0x" + "bb" * 32, "timestamp": seal_dt.isoformat()}

    monkeypatch.setattr(sellmon, "_fetch_block_by_height", _block)


async def _drive_lock(sell_env, quote_id: str | None, polls: int = 1):
    sell_env["transfers"] = [_lock_tx(quote_id)]
    for _ in range(polls):
        await sellmon.poll_sells_once()
        sell_env["transfers"] = []


@pytest.mark.asyncio
async def test_p1_window_lock_with_quote_held_never_pays(sell_env, monkeypatch):
    """The catch-all verbatim, payment side: the lock seals inside the
    startup window — the original timeline may have paid it (possibly with
    a drifted amount the scan gates cannot match). Born into machine-
    terminal review; no ETH release, no processing, across polls."""
    quote_id = _insert_quote()  # watermark = now
    _pin_window(start_offset=3600)  # startup one hour out — now is inside the window
    _script_lock_block(monkeypatch, datetime.now(UTC) + timedelta(seconds=60))
    await _drive_lock(sell_env, quote_id, polls=3)
    row = get_sell_lock_by_ait_tx_hash(LOCK)
    assert row is not None, "the lock must still be ledgered — review rows are the record"
    assert row["status"] == "needs_review_sweep", f"a window lock must hold machine-terminal, got {row['status']}"
    assert "restore-window" in (row.get("error") or ""), "the error must name the restore window for the operator"
    assert sell_env["eth_sends"] == [], f"window lock paid by itself: {sell_env['eth_sends']}"
    assert sell_env["ait_sends"] == [], f"window lock moved AIT by itself: {sell_env['ait_sends']}"


@pytest.mark.asyncio
async def test_p2_window_orphan_lock_held_not_refunded(sell_env, monkeypatch):
    """The auditor's second sentence verbatim: "In that window a lock with
    an unknown quote should be held, not refunded." The unknown quote may
    be a restore artifact — the quote write was in the lost window — so
    the orphan shape proves nothing. Held, never refunded — even with the
    chain aged well past the orphan window."""
    _insert_quote()  # any row establishes the watermark; the lock carries no quote
    _pin_window(start_offset=3600)
    _script_lock_block(monkeypatch, datetime.now(UTC) + timedelta(seconds=60))
    sell_env["chain_height"] = 2000  # far past the orphan window for a lock at 900
    await _drive_lock(sell_env, None, polls=3)
    row = get_sell_lock_by_ait_tx_hash(LOCK)
    assert row is not None
    assert row["status"] == "needs_review_sweep", f"a window orphan must hold, got {row['status']}"
    assert sell_env["ait_sends"] == [], (
        f"window orphan refunded although the quote's absence may be a restore artifact: {sell_env['ait_sends']}"
    )


@pytest.mark.asyncio
async def test_p3_pre_window_lock_processes_normally(sell_env, monkeypatch):
    """Both-ways control: a lock sealed BEFORE the watermark is outside the
    window — the scan gates own that population; normal processing."""
    quote_id = _insert_quote()
    _pin_window(start_offset=3600)
    _script_lock_block(monkeypatch, datetime.now(UTC) - timedelta(seconds=7200))  # long before the watermark
    await _drive_lock(sell_env, quote_id)
    row = get_sell_lock_by_ait_tx_hash(LOCK)
    assert row is not None and row["status"] != "needs_review_sweep", (
        f"a pre-window lock must not be window-held, got {row and row['status']}"
    )


@pytest.mark.asyncio
async def test_p4_post_startup_lock_processes_normally(sell_env, monkeypatch):
    """Both-ways control: a lock sealed after the service start can never
    have been paid by a dead timeline — normal processing."""
    quote_id = _insert_quote()
    _pin_window(start_offset=-3600)  # startup an hour ago — the service "has been running"
    _script_lock_block(monkeypatch, datetime.now(UTC))
    await _drive_lock(sell_env, quote_id)
    row = get_sell_lock_by_ait_tx_hash(LOCK)
    assert row is not None and row["status"] != "needs_review_sweep", (
        f"a post-startup lock must not be window-held, got {row and row['status']}"
    )


@pytest.mark.asyncio
async def test_p5_empty_ledger_has_no_window(sell_env, monkeypatch):
    """A fresh install has no restore boundary: nothing is window-held even
    with chain time inside what would be the window. No rows exist before
    the lock arrives, so the watermark is None."""
    _pin_window(start_offset=3600)
    _script_lock_block(monkeypatch, datetime.now(UTC) + timedelta(seconds=60))
    quote_id = _insert_quote()
    # remove every row — the fresh-install ledger shape at startup
    from wallet_app.bridge.bridge_db import _connect_db

    conn = _connect_db()
    for table in ("bridge_sell_locks", "bridge_sell_quotes", "exchange_settlements", "eth_withdrawals", "eth_deposits"):
        try:
            conn.execute(f"DELETE FROM {table}")  # nosec B608
        except sqlite3.Error:
            pass
    conn.commit()
    brw.reset_for_tests()
    brw._SERVICE_START_TS = time.time() + 3600
    await _drive_lock(sell_env, quote_id)
    row = get_sell_lock_by_ait_tx_hash(LOCK)
    assert row is not None and row["status"] != "needs_review_sweep", (
        f"an empty ledger must not produce window holds, got {row and row['status']}"
    )


@pytest.mark.asyncio
async def test_p6_unreadable_lock_block_defers(sell_env, monkeypatch):
    """The seal time is undecidable when the lock block is unreadable — the
    transient shape: nothing is inserted, nothing pays, the inbox row
    retries next poll. Never a reason to skip the check."""
    quote_id = _insert_quote()
    _pin_window(start_offset=3600)
    _script_lock_block(monkeypatch, None)
    await _drive_lock(sell_env, quote_id)
    row = get_sell_lock_by_ait_tx_hash(LOCK)
    assert row is None, "an undecidable seal time must defer the insert, not skip the check"
    assert sell_env["eth_sends"] == [] and sell_env["ait_sends"] == []


def test_p7_watermark_is_the_newest_write(sell_env):
    """The watermark derivation itself: the newest created_at across the
    row-bearing tables, python-side ordering across mixed stamp formats."""
    _insert_quote()
    now = time.time()
    brw.reset_for_tests()
    watermark = brw.ledger_watermark_ts()
    assert watermark is not None and abs(watermark - now) < 30, (
        f"the watermark must track the rows' newest created_at, got {watermark} vs now {now}"
    )
    # frozen at first evaluation — a later row does not move it
    _insert_quote()
    assert brw.ledger_watermark_ts() == watermark, "the watermark is a startup property — frozen"


def test_p8_window_membership_edges(sell_env):
    """The boundary arithmetic: inclusive endpoints, empty-ledger absence."""
    brw.reset_for_tests()
    brw._SERVICE_START_TS = 2000.0
    brw._WATERMARK_TS = 1000.0
    brw._WATERMARK_EVALUATED = True
    assert brw.in_restore_window(1000.0), "the watermark endpoint is inside (inclusive)"
    assert brw.in_restore_window(2000.0), "the startup endpoint is inside (inclusive)"
    assert brw.in_restore_window(1500.0)
    assert not brw.in_restore_window(999.0), "before the watermark is pre-window"
    assert not brw.in_restore_window(2001.0), "after startup is live processing"
    brw._WATERMARK_TS = None
    assert not brw.in_restore_window(1500.0), "no watermark — no window"
