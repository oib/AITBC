"""#5197 AUDIT-WALLET-RESTORE-REFUND-AFTER-ETH-1 — an automatic refund must
look for the ETH payment on the ETH chain first.

Post-restore the sell lane checks the ETH chain before it sends ETH, but
before it sends the AIT BACK it scans only the AIT chain (#5092). If the
original run stopped between the ETH payment and the sealed AIT treasury
transfer, the customer gets both. The auditor's direction verbatim: "An
automatic refund of a sale without a recorded ETH payment first looks for
one on the ETH chain, with the same scan as the release. Found or not
provable: hold. The deadline alone is not proof that nothing was paid."

Harness: the #5092 restore harness shape — backup rows written directly
and aged honestly, scan evidence scripted in ``eth_blocks``.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from test_sell_escrow_monitor import (
    SHOP_AIT,
    SHOP_ETH,
    TEST_ESCROW_KEY,
    TEST_ETH_ADDRESS,
    TEST_ETH_PRIVATE_KEY,
    TEST_TREASURY,
    _escrow_address,
    _insert_quote,
    _install_chain_stubs,
    _sealed_sweep_tx,
)
from wallet_app.bridge import bridge_withdraw_monitor as wdm
from wallet_app.bridge import sell_escrow_monitor as sellmon
from wallet_app.bridge.bridge_db import _connect_db, get_sell_lock_by_ait_tx_hash, init_db
from wallet_app.bridge.bridge_db_sell import insert_sell_lock

LOCK = "0x" + "aa" * 32
PAY_HASH = "0x" + "cc" * 32


@pytest.fixture
def sell_env(tmp_path, monkeypatch):
    """Mirror of the sell-monitor harness environment (kept deliberately in
    lockstep with test_restore_orphan_refund_5092.sell_env) plus the
    scripted-block eth rpc seam the first-release scan harness uses."""
    import json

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

    # the scan evidence lives in state["eth_blocks"] — same rebind as the
    # first-release harness
    from test_sell_escrow_monitor import _eth_rpc_stub

    monkeypatch.setattr(
        wdm,
        "_eth_rpc",
        _eth_rpc_stub(receipts=state["receipts"], nonces=state["nonces"], blocks=state["eth_blocks"]),
    )

    from unittest.mock import patch

    with patch("wallet_app.bridge.bridge_db.DB_PATH", str(db_path)):
        init_db()
        state["escrow"] = escrow
        yield state


def _payment_tx(to: str = SHOP_ETH, value: int = 0, tx_hash: str = PAY_HASH) -> dict:
    return {
        "hash": tx_hash,
        "from": TEST_ETH_ADDRESS,
        "to": to,
        "value": hex(value),
        "nonce": hex(3),
    }


def _backup_row(
    *,
    status: str = "locked",
    quote_id: str | None,
    eth_amount: Decimal | None = None,
    hours: float = 2.0,
    locked_height: int = 400,
    txh: str = LOCK,
) -> None:
    """The shape of a row restored from a backup taken ``hours`` ago — the
    auditor's matrix verbatim: written directly, aged honestly."""
    insert_sell_lock(
        ait_tx_hash=txh,
        shop_ait_address=SHOP_AIT,
        amount_ait=Decimal("10"),
        quote_id=quote_id,
        shop_eth_address=SHOP_ETH,
        eth_amount=eth_amount,
        status=status,
        locked_height=locked_height,
        lock_block_hash="0x" + "bb" * 32,
    )
    aged = (datetime.now(UTC) - timedelta(hours=hours)).isoformat()
    conn = _connect_db()
    conn.execute(
        "UPDATE bridge_sell_locks SET created_at = ?, locked_at = ? WHERE ait_tx_hash = ?",
        (aged, aged, txh),
    )
    conn.commit()
    conn.close()


def _seal_payment(sell_env, wei: int, *, reverted: bool = False) -> None:
    """The original timeline's ETH payment, sealed on the faked chain inside
    the scan horizon."""
    sell_env["eth_blocks"][499] = {"transactions": [_payment_tx(value=wei)]}
    sell_env["receipts"][PAY_HASH] = {"status": "0x0" if reverted else "0x1"}


async def _drive(sell_env) -> None:
    sell_env["transfers"] = []
    await sellmon.poll_sells_once()


def _refund_broadcasts(sell_env) -> list:
    return [tx for tx in sell_env["ait_sends"] if str(tx.get("to", "")).lower() == SHOP_AIT.lower()]


def _price() -> Decimal:
    """The exact ETH amount a 10-AIT sale prices to in this harness — the
    same arithmetic _insert_quote documents."""
    fee_ait = (Decimal("10") * Decimal("0.005")).quantize(Decimal("0.000001"))
    net_ait = Decimal("10") - fee_ait
    return (net_ait * Decimal("0.28") / Decimal("3000")).quantize(Decimal("0.00000001"))


@pytest.mark.asyncio
async def test_p1_backup_locked_row_deadline_refund_holds_when_unprovable(sell_env):
    """Matrix row 1 verbatim: the backup carries the sale as `locked`
    (unpriced — the original timeline priced and paid AFTER the backup) and
    it comes back past the deadline. The amount the original timeline paid
    is unknowable post-restore — not provable — HOLD, never refund."""
    quote_id = _insert_quote()
    _backup_row(status="locked", quote_id=quote_id)  # no eth_amount — the backup predates pricing
    _seal_payment(sell_env, wei=int(_price() * Decimal(10**18)))
    await _drive(sell_env)
    row = get_sell_lock_by_ait_tx_hash(LOCK)
    assert row is not None
    assert _refund_broadcasts(sell_env) == [], (
        f"DOUBLE COMPENSATION — AIT refunded although the ETH payment may be sealed: {_refund_broadcasts(sell_env)}"
    )
    assert row["status"] == "needs_review_sweep", f"an unprovable refund must hold machine-terminal, got {row['status']}"


@pytest.mark.asyncio
async def test_p2_backup_queued_reserve_row_holds_on_exact_match(sell_env):
    """Matrix row 2 verbatim: backup carries the sale as `queued_reserve`
    WITH its priced amount; the sealed payment matches exactly — the scan
    finds it — HOLD."""
    quote_id = _insert_quote()
    price = _price()
    _backup_row(status="queued_reserve", quote_id=quote_id, eth_amount=price)
    _seal_payment(sell_env, wei=int(price * Decimal(10**18)))
    await _drive(sell_env)
    row = get_sell_lock_by_ait_tx_hash(LOCK)
    assert row is not None
    assert _refund_broadcasts(sell_env) == [], (
        f"DOUBLE COMPENSATION — AIT refunded on top of the sealed exact-amount payment: {_refund_broadcasts(sell_env)}"
    )
    assert row["status"] == "needs_review_sweep", f"a matched payment must hold, got {row['status']}"


@pytest.mark.asyncio
async def test_p3_orphan_refund_holds_when_unprovable(sell_env):
    """Matrix row 3 verbatim: the quote is lost (restore artifact) so the
    lock orphans, and it is outside the restore window. The orphan was
    never priced in this timeline — the original's payment amount is
    unknowable — unprovable — HOLD, never refund."""
    _backup_row(status="orphaned", quote_id=None, locked_height=100)
    _seal_payment(sell_env, wei=int(_price() * Decimal(10**18)))
    await _drive(sell_env)
    row = get_sell_lock_by_ait_tx_hash(LOCK)
    assert row is not None
    assert _refund_broadcasts(sell_env) == [], (
        f"DOUBLE COMPENSATION — orphan refunded although payment status is unprovable: {_refund_broadcasts(sell_env)}"
    )
    assert row["status"] == "needs_review_sweep", f"got {row['status']}"


@pytest.mark.asyncio
async def test_p4_clean_chain_refund_proceeds(sell_env):
    """Both-ways control: priced row, deadline past, NOTHING sealed on the
    ETH chain — the legitimate refund must still proceed exactly once."""
    quote_id = _insert_quote()
    _backup_row(status="locked", quote_id=quote_id, eth_amount=_price())
    await _drive(sell_env)
    assert _refund_broadcasts(sell_env), (
        f"a legitimate refund must proceed — sends {sell_env['ait_sends']}, row {get_sell_lock_by_ait_tx_hash(LOCK)}"
    )
    row = get_sell_lock_by_ait_tx_hash(LOCK)
    assert row["status"] != "needs_review_sweep", (
        f"a clean-chain refund must not be held, got {row['status']}: {row.get('error')!r}"
    )


@pytest.mark.asyncio
async def test_p5_inconclusive_scan_holds(sell_env, monkeypatch):
    """The auditor's second sentence: not provable — hold. RPC failure
    mid-scan means the absence of payment cannot be proven."""
    from test_sell_escrow_monitor import _eth_rpc_stub

    quote_id = _insert_quote()
    _backup_row(status="locked", quote_id=quote_id, eth_amount=_price())
    monkeypatch.setattr(
        wdm,
        "_eth_rpc",
        _eth_rpc_stub(receipts=sell_env["receipts"], nonces=sell_env["nonces"], block_fetch_errors=True),
    )
    await _drive(sell_env)
    row = get_sell_lock_by_ait_tx_hash(LOCK)
    assert row is not None
    assert _refund_broadcasts(sell_env) == [], "refunded with the scan inconclusive — fail-open"
    assert row["status"] == "needs_review_sweep", f"an inconclusive scan must hold, got {row['status']}"


@pytest.mark.asyncio
async def test_p6_reverted_payment_does_not_hold(sell_env):
    """Both-ways control: a matching tx that REVERTED moved no value — not
    payment evidence; the refund proceeds."""
    quote_id = _insert_quote()
    price = _price()
    _backup_row(status="locked", quote_id=quote_id, eth_amount=price)
    _seal_payment(sell_env, wei=int(price * Decimal(10**18)), reverted=True)
    await _drive(sell_env)
    assert _refund_broadcasts(sell_env), (
        f"a reverted match is not evidence — the refund must proceed; row {get_sell_lock_by_ait_tx_hash(LOCK)}"
    )


@pytest.mark.asyncio
async def test_p7_settled_on_ait_chain_still_holds(sell_env):
    """Control: the #5092 AIT-chain scan is unaffected — a lock whose
    treasury settlement is sealed on the AIT chain holds exactly as
    before (the two scans compose, neither replaces the other)."""
    quote_id = _insert_quote()
    _backup_row(status="locked", quote_id=quote_id, eth_amount=_price())
    sell_env["transfers"] = [_sealed_sweep_tx(sell_ref=LOCK, to=TEST_TREASURY, ait=Decimal("10"), nonce=0)]
    await sellmon.poll_sells_once()
    assert _refund_broadcasts(sell_env) == [], "the #5092 settled-on-chain hold regressed"
    row = get_sell_lock_by_ait_tx_hash(LOCK)
    assert row["status"] == "needs_review_sweep", f"got {row['status']}"
