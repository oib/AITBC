"""#5092 AUDIT-WALLET-RESTORED-LEDGER-PAYS-AGAIN-1 — sell-lane ETH
first-release scan gate (audit case 2).

The defect verbatim: "quote in it, lock not — ETH sent twice". A restored
ledger re-creates the lock row from the chain without an intent; nothing
local proves the original timeline's ETH payment to the shop. The gate
scans the ETH chain for a receipt-verified payment of exactly the row's
recipient+amount since the LOCK's own chain time (the auditor's direction
verbatim). Recipient+amount evidence is HOLD-only, never adopt: the row
parks the machine-terminal needs_review_sweep; inconclusive scans fail closed through the lane's
transient-reserve error shape; cap-hit rows park for review.

Harness: the sell-monitor harness with the extended eth rpc stub — scripted
blocks carry the payment evidence; the scan executes honestly in every
drive.
"""

from __future__ import annotations

import json
from decimal import Decimal

import pytest

from test_sell_escrow_monitor import (
    SHOP_ETH,
    TEST_ESCROW_KEY,
    TEST_ETH_ADDRESS,
    TEST_ETH_PRIVATE_KEY,
    TEST_TREASURY,
    _escrow_address,
    _insert_quote,
    _install_chain_stubs,
    _lock_tx,
)
from wallet_app.bridge import bridge_withdraw_monitor as wdm
from wallet_app.bridge import sell_escrow_monitor as sellmon
from wallet_app.bridge import sell_escrow_settlement as ses
from wallet_app.bridge.bridge_db import get_sell_lock_by_ait_tx_hash, get_sell_quote, init_db

LOCK = "0x" + "aa" * 32
PAY_HASH = "0xpaid"


@pytest.fixture
def sell_env(tmp_path, monkeypatch):
    """Mirror of the sell-monitor harness environment (kept deliberately in
    lockstep with test_restore_orphan_refund_5092.sell_env)."""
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

    # #5092: rebind the eth rpc stub with this file's scripted-block dict —
    # the scan evidence lives in state["eth_blocks"].
    from test_sell_escrow_monitor import _eth_rpc_stub

    monkeypatch.setattr(
        wdm,
        "_eth_rpc",
        _eth_rpc_stub(receipts=state["receipts"], nonces=state["nonces"], blocks=state["eth_blocks"]),
    )

    # #5202: this whole file simulates RESTORED rows — locks that sealed in
    # the dead timeline, before this service start. The era skip (#5202)
    # reads the lock's chain-seal time, and the harness default stamps it
    # now — in-era — which would skip the scan these pins exist to exercise
    # (several would pass vacuously). The honest positioning is chain truth:
    # seal the lock 1h before the conftest-pinned service start (now-2h),
    # exactly what a restored lock looks like. Per-test rebinds (unreadable
    # block, ancient cap-hit) still override.
    import time as _time
    from datetime import UTC as _UTC
    from datetime import datetime as _datetime

    async def _restore_era_seal_block(height: int):
        return {
            "height": height,
            "hash": "0x" + "bb" * 32,
            "timestamp": _datetime.fromtimestamp(_time.time() - 3 * 3600, _UTC).isoformat(),
        }

    monkeypatch.setattr(ses, "_fetch_block_by_height", _restore_era_seal_block)
    monkeypatch.setattr(sellmon, "_fetch_block_by_height", _restore_era_seal_block)

    from unittest.mock import patch

    with patch("wallet_app.bridge.bridge_db.DB_PATH", str(db_path)):
        init_db()
        state["escrow"] = escrow
        yield state


def _quote_wei(quote_id: str) -> int:
    """The exact wei the lane will sign — read off the quote row the pricing
    path itself uses, never a re-derivation."""
    quote = get_sell_quote(quote_id)
    return int(Decimal(str(quote["eth_amount"])) * Decimal(10**18))


def _payment_tx(to: str = SHOP_ETH, value: int = 0, tx_hash: str = PAY_HASH, sender: str = TEST_ETH_ADDRESS) -> dict:
    return {
        "hash": tx_hash,
        "from": sender,
        "to": to,
        "value": hex(value),
        "nonce": hex(3),
    }


async def _drive_release(sell_env, quote_id: str):
    """One poll with the lock present — the lane walks admission to the
    release gate exactly as in production."""
    sell_env["transfers"] = [_lock_tx(quote_id)]
    await sellmon.poll_sells_once()


@pytest.mark.asyncio
async def test_p1_sealed_payment_since_lock_holds_never_repays(sell_env):
    """The case-2 defect verbatim: the original timeline's ETH payment to
    the shop is sealed on chain. The re-created lock must NOT pay again —
    it holds needs_review_sweep with the restore-suspect alert."""
    quote_id = _insert_quote()
    wei = _quote_wei(quote_id)
    sell_env["eth_blocks"][499] = {"transactions": [_payment_tx(value=wei)]}
    sell_env["receipts"][PAY_HASH] = {"status": "0x1"}
    await _drive_release(sell_env, quote_id)
    assert sell_env["eth_sends"] == [], (
        f"DOUBLE PAYMENT — release broadcast although the payment is sealed on chain: {sell_env['eth_sends']}"
    )
    assert sell_env["ait_sends"] == [], (
        f"COMPOUND LOSS — AIT refund broadcast on top of the sealed ETH payment: {sell_env['ait_sends']}"
    )
    row = get_sell_lock_by_ait_tx_hash(LOCK)
    assert row["status"] == "needs_review_sweep", (
        f"the row must hold at the machine-terminal review status, got {row['status']} — "
        "plain needs_review decays: the inflight pass refunds intent-less rows as never-broadcast"
    )


@pytest.mark.asyncio
async def test_p2_scan_inconclusive_fails_closed(sell_env, monkeypatch):
    """ETH block fetches fail mid-scan — the scan cannot prove absence;
    nothing signs, the row stays retryable (the lane's transient shape)."""
    quote_id = _insert_quote()
    from test_sell_escrow_monitor import _eth_rpc_stub

    monkeypatch.setattr(
        wdm,
        "_eth_rpc",
        _eth_rpc_stub(receipts=sell_env["receipts"], nonces=sell_env["nonces"], block_fetch_errors=True),
    )
    await _drive_release(sell_env, quote_id)
    assert sell_env["eth_sends"] == [], "signed a release with the scan inconclusive — fail-open"
    row = get_sell_lock_by_ait_tx_hash(LOCK)
    assert row is None or row["status"] in ("locked",), (
        f"a transient scan failure must leave the row retryable, got {row and row['status']}"
    )


@pytest.mark.asyncio
async def test_p3_clean_chain_release_proceeds(sell_env):
    """Both-ways control: a genuine first release signs exactly once."""
    quote_id = _insert_quote()
    await _drive_release(sell_env, quote_id)
    assert len(sell_env["eth_sends"]) == 1, "a genuine first release must proceed"
    row = get_sell_lock_by_ait_tx_hash(LOCK)
    assert row["status"] == "releasing"


@pytest.mark.asyncio
async def test_p4_reverted_match_does_not_hold(sell_env):
    """A matching tx that REVERTED moved no value — not payment evidence."""
    quote_id = _insert_quote()
    wei = _quote_wei(quote_id)
    sell_env["eth_blocks"][499] = {"transactions": [_payment_tx(value=wei)]}
    sell_env["receipts"][PAY_HASH] = {"status": "0x0"}
    await _drive_release(sell_env, quote_id)
    assert len(sell_env["eth_sends"]) == 1


@pytest.mark.asyncio
async def test_p5_payment_before_lock_time_does_not_hold(sell_env):
    """A match predating the lock itself cannot be this lock's payment —
    the scan horizon is the lock's chain time."""
    quote_id = _insert_quote()
    wei = _quote_wei(quote_id)
    # deep-past block: timestamp long before the lock's seal time
    sell_env["eth_blocks"][100] = {
        "transactions": [_payment_tx(value=wei)],
        "timestamp": 1000000000,  # 2001
    }
    # #5202: the restore-era seal (3h ago) pushes the scan horizon beyond
    # the harness chain's dense 100-minute span — the walk would reach the
    # evidence height before ever crossing the horizon. Script the crossing
    # honestly: block 300 stamps older than the horizon, so the walk
    # terminates there and the pre-lock evidence at 100 is never scanned —
    # exactly the horizon mechanism this pin exists for.
    import time as _time

    sell_env["eth_blocks"][300] = {"transactions": [], "timestamp": int(_time.time()) - 5 * 3600}
    sell_env["receipts"][PAY_HASH] = {"status": "0x1"}
    await _drive_release(sell_env, quote_id)
    assert len(sell_env["eth_sends"]) == 1


@pytest.mark.asyncio
async def test_p6_wrong_recipient_does_not_hold(sell_env):
    """A same-amount payment to a different recipient is not this row's."""
    quote_id = _insert_quote()
    wei = _quote_wei(quote_id)
    sell_env["eth_blocks"][499] = {"transactions": [_payment_tx(value=wei, to="0x9999999999999999999999999999999999999999")]}
    sell_env["receipts"][PAY_HASH] = {"status": "0x1"}
    await _drive_release(sell_env, quote_id)
    assert len(sell_env["eth_sends"]) == 1


@pytest.mark.asyncio
async def test_p7_wrong_amount_does_not_hold(sell_env):
    """A same-recipient payment of a different amount is not this row's —
    the pricing-drift caveat cuts both ways."""
    quote_id = _insert_quote()
    wei = _quote_wei(quote_id)
    sell_env["eth_blocks"][499] = {"transactions": [_payment_tx(value=wei + 1)]}
    sell_env["receipts"][PAY_HASH] = {"status": "0x1"}
    await _drive_release(sell_env, quote_id)
    assert len(sell_env["eth_sends"]) == 1


@pytest.mark.asyncio
async def test_p8_unreadable_lock_block_fails_closed(sell_env, monkeypatch):
    """The lock's own chain block unreadable — the horizon is unprovable,
    the scan cannot bound itself: nothing signs, row stays retryable."""

    async def _none_block(height):
        return None

    monkeypatch.setattr(ses, "_fetch_block_by_height", _none_block)
    quote_id = _insert_quote()
    await _drive_release(sell_env, quote_id)
    assert sell_env["eth_sends"] == [], "signed without a provable scan horizon"
    row = get_sell_lock_by_ait_tx_hash(LOCK)
    assert row is None or row["status"] == "locked"


@pytest.mark.asyncio
async def test_p9_foreign_sender_payment_does_not_hold(sell_env):
    """The payment must come from the bridge wallet — a third-party transfer
    of the same shape is coincidence, not evidence."""
    quote_id = _insert_quote()
    wei = _quote_wei(quote_id)
    sell_env["eth_blocks"][499] = {
        "transactions": [_payment_tx(value=wei, sender="0x7777777777777777777777777777777777777777")]
    }
    sell_env["receipts"][PAY_HASH] = {"status": "0x1"}
    await _drive_release(sell_env, quote_id)
    assert len(sell_env["eth_sends"]) == 1


@pytest.mark.asyncio
async def test_p10_cap_hit_holds_never_guesses(sell_env, monkeypatch):
    """The lock is too old for the scan to reach its horizon within the
    block cap — the ancient-restore population. Held, never signed."""
    from datetime import UTC, datetime

    # the lock's chain time is deep in the past while eth blocks stay
    # recent — the horizon is unreachable within the tiny test cap
    async def _old_block(height):
        return {"height": height, "hash": "0x" + "bb" * 32, "timestamp": datetime(2001, 9, 9, tzinfo=UTC).isoformat()}

    monkeypatch.setattr(ses, "_fetch_block_by_height", _old_block)
    from wallet_app.bridge import bridge_withdraw_shared

    orig = bridge_withdraw_shared._FIRST_RELEASE_SCAN_MAX_BLOCKS
    bridge_withdraw_shared._FIRST_RELEASE_SCAN_MAX_BLOCKS = 10
    try:
        quote_id = _insert_quote()
        await _drive_release(sell_env, quote_id)
    finally:
        bridge_withdraw_shared._FIRST_RELEASE_SCAN_MAX_BLOCKS = orig
    assert sell_env["eth_sends"] == [], "signed although the scan never reached the horizon"
    row = get_sell_lock_by_ait_tx_hash(LOCK)
    assert row["status"] == "needs_review_sweep", f"a cap-hit row must hold machine-terminal, got {row['status']}"


@pytest.mark.asyncio
async def test_p11_held_row_never_decays_to_refund(sell_env):
    """The decisive multi-poll pin: a scan-held row must be machine-terminal.
    Plain needs_review is machine-owned — the inflight pass re-verifies it
    every poll, and an intent-less row composes as never-broadcast: proven
    absence "by construction" — true in one timeline, false across a restore.
    The decay paid the AIT refund on top of the original timeline's sealed
    ETH payment: the exact compound loss this gate exists to prevent. The
    hold must sit at needs_review_sweep, the lane's operator-gated terminal
    status, across any number of polls."""
    quote_id = _insert_quote()
    wei = _quote_wei(quote_id)
    sell_env["eth_blocks"][499] = {"transactions": [_payment_tx(value=wei)]}
    sell_env["receipts"][PAY_HASH] = {"status": "0x1"}
    await _drive_release(sell_env, quote_id)
    row = get_sell_lock_by_ait_tx_hash(LOCK)
    assert row["status"] == "needs_review_sweep", f"setup — the scan must hold the row, got {row['status']}"
    for poll in range(3):
        sell_env["transfers"] = []
        await sellmon.poll_sells_once()
        row = get_sell_lock_by_ait_tx_hash(LOCK)
        assert row["status"] == "needs_review_sweep", (
            f"poll {poll + 2}: the held row decayed to {row['status']} — the machine must never touch it"
        )
        assert sell_env["ait_sends"] == [], (
            f"poll {poll + 2}: COMPOUND LOSS — refund broadcast on top of the sealed ETH payment"
        )
        assert sell_env["eth_sends"] == [], f"poll {poll + 2}: double payment"
