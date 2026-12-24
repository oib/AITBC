"""#5197 AUDIT-WALLET-RESTORE-REFUND-AFTER-ETH-1 — exchange-lane pins.

The auditor: the exchange lane's `_handle_locked` does the same (read, not
tested) — an automatic refund of a trade without a recorded ETH payment
must first scan the ETH chain; found or not provable — hold. The deadline
alone is not proof that nothing was paid.

Harness: the exchange-settlement harness machinery, rows written directly
and aged honestly — the restore shape verbatim.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from test_exchange_settlement_monitor import (
    SELLER_AIT,
    SELLER_ETH,
    TEST_ETH_ADDRESS,
    _cfg,
    _eth_rpc_stub,
    _trade_row,
)
from test_restore_first_release_exchange_5092 import exchange_env as _imported_exchange_env
from wallet_app.bridge import bridge_withdraw_monitor as wdm
from wallet_app.bridge import exchange_settlement_monitor as esm
from wallet_app.bridge.bridge_db import get_exchange_settlement

exchange_env = _imported_exchange_env

AMOUNT_WEI = 10**15  # the fixture row's eth_amount: 0.001 ETH
PAY_HASH = "0xpayeddeadbeef"


def _age_row(hours: float = 2.0, ref_id: int = 1) -> None:
    """Age the settlement row honestly — the backup is ``hours`` old."""
    from wallet_app.bridge.bridge_db import _connect_db

    aged = (datetime.now(UTC) - timedelta(hours=hours)).isoformat()
    conn = _connect_db()
    conn.execute("UPDATE exchange_settlements SET created_at = ? WHERE kind = 'trade' AND ref_id = ?", (aged, ref_id))
    conn.commit()
    conn.close()


def _payment_tx(value: int = AMOUNT_WEI, tx_hash: str = PAY_HASH) -> dict:
    return {
        "hash": tx_hash,
        "from": TEST_ETH_ADDRESS,
        "to": SELLER_ETH,
        "value": hex(value),
        "nonce": hex(3),
    }


def _script_blocks(exchange_env, monkeypatch, blocks: dict, **kw):
    monkeypatch.setattr(
        wdm,
        "_eth_rpc",
        _eth_rpc_stub(receipts=exchange_env["receipts"], nonces=exchange_env["nonces"], blocks=blocks, **kw),
    )


async def _drive(exchange_env, row):
    cfg = _cfg(exchange_env)
    # re-read after aging — the deadline check reads the row's own created_at
    fresh = get_exchange_settlement(str(row["kind"]), int(row["ref_id"]))
    await esm._handle_locked(cfg, fresh)


def _refund_broadcasts(exchange_env) -> list:
    return [tx for tx in exchange_env["ait_sends"] if str(tx.get("to", "")).lower() == SELLER_AIT.lower()]


@pytest.mark.asyncio
async def test_pe1_deadline_refund_holds_on_sealed_payment(exchange_env, monkeypatch):
    """The exchange-lane defect verbatim: trade restored as `locked` (no
    release intent — the original timeline paid after the backup), back
    past the deadline, payment sealed on the ETH chain. The refund must
    never sign — the row holds machine-terminal."""
    row = _trade_row()  # locked, no eth_tx_hash — the restore shape
    _age_row()
    blocks = {499: {"transactions": [_payment_tx()]}}
    exchange_env["receipts"][PAY_HASH] = {"status": "0x1"}
    _script_blocks(exchange_env, monkeypatch, blocks)
    await _drive(exchange_env, row)
    assert _refund_broadcasts(exchange_env) == [], (
        f"DOUBLE COMPENSATION — AIT refunded on top of the sealed ETH payment: {_refund_broadcasts(exchange_env)}"
    )
    fresh = get_exchange_settlement("trade", 1)
    assert fresh["status"] == "needs_review_sweep", f"a matched payment must hold, got {fresh['status']}"


@pytest.mark.asyncio
async def test_pe2_clean_chain_deadline_refund_proceeds(exchange_env):
    """Both-ways control: nothing sealed on the ETH chain — the legitimate
    deadline refund must still proceed."""
    row = _trade_row()
    _age_row()
    await _drive(exchange_env, row)
    assert _refund_broadcasts(exchange_env), (
        f"a legitimate refund must proceed — sends {exchange_env['ait_sends']}, row {get_exchange_settlement('trade', 1)}"
    )
    fresh = get_exchange_settlement("trade", 1)
    assert fresh["status"] != "needs_review_sweep", (
        f"a clean-chain refund must not be held, got {fresh['status']}: {fresh.get('error')!r}"
    )


@pytest.mark.asyncio
async def test_pe3_inconclusive_scan_holds(exchange_env, monkeypatch):
    """Not provable — hold: RPC failure mid-scan means absence cannot be
    proven; the refund must never sign."""
    row = _trade_row()
    _age_row()
    _script_blocks(exchange_env, monkeypatch, {}, block_fetch_errors=True)
    await _drive(exchange_env, row)
    assert _refund_broadcasts(exchange_env) == [], "refunded with the scan inconclusive — fail-open"
    fresh = get_exchange_settlement("trade", 1)
    assert fresh["status"] == "needs_review_sweep", f"an inconclusive scan must hold, got {fresh['status']}"


@pytest.mark.asyncio
async def test_pe4_reverted_payment_does_not_hold(exchange_env, monkeypatch):
    """Both-ways control: a matching tx that REVERTED moved no value — the
    refund proceeds."""
    row = _trade_row()
    _age_row()
    blocks = {499: {"transactions": [_payment_tx()]}}
    exchange_env["receipts"][PAY_HASH] = {"status": "0x0"}
    _script_blocks(exchange_env, monkeypatch, blocks)
    await _drive(exchange_env, row)
    assert _refund_broadcasts(exchange_env), (
        f"a reverted match is not evidence — the refund must proceed; row {get_exchange_settlement('trade', 1)}"
    )


@pytest.mark.asyncio
async def test_pe5_order_refund_rows_never_scan_gated(exchange_env, monkeypatch):
    """Guard: order_refund rows have no ETH leg at all — the gate passes
    them trivially. Even with a recipient+amount-matching payment sealed
    on chain, the refund proceeds: the match can only ever be some trade's
    payment, never this row's (it is not a trade)."""
    from wallet_app.bridge.bridge_db import insert_exchange_settlement

    sid = insert_exchange_settlement(
        "order_refund",
        -20,
        buy_order_id=None,
        sell_order_id=20,
        buyer_address=None,
        seller_address=SELLER_AIT,
        seller_eth_address=SELLER_ETH,
        amount_ait=Decimal("10"),
        eth_amount=None,
        fee_ait=Decimal("0"),
        lock_tx_hash="0x" + "ab" * 32,
    )
    assert sid
    blocks = {499: {"transactions": [_payment_tx()]}}
    exchange_env["receipts"][PAY_HASH] = {"status": "0x1"}
    _script_blocks(exchange_env, monkeypatch, blocks)
    cfg = _cfg(exchange_env)
    row = get_exchange_settlement("order_refund", -20)
    await esm._process_settlement(cfg, row)
    assert _refund_broadcasts(exchange_env), (
        f"an order_refund has no ETH leg — nothing may gate its refund; row {get_exchange_settlement('order_refund', -20)}"
    )
