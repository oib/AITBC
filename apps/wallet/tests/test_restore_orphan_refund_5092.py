"""#5092 AUDIT-WAL-RESTORED-LEDGER-RELEASES-AGAIN-1 — case 3/5 pins (sell lane).

The audit verbatim: a restored ledger missing the quote — "ETH was paid,
then the lock counts as an orphan and a 10 AIT refund is sent to the shop"
— the shop ends with BOTH the ETH and the AIT. The escrow outflow carries
the exact lock reference (payload.sell_ref IS the lock's tx hash), so chain
truth is decidable before any sweep signature: a sealed outflow to treasury
means settled (hold — never refund), one to the shop means already refunded
(adopt, never refund again), inconclusive scan means defer (fail closed).
"""

from __future__ import annotations

from decimal import Decimal

import pytest

# the sell-lane harness machinery: plain builders + the documented-shared
# stub installer, wired into this file's own fixture (the codebase carries
# no cross-file fixture imports — the pin file is self-contained)
from apps.wallet.tests.test_sell_escrow_monitor import (
    SHOP_AIT,
    TEST_ESCROW_KEY,
    TEST_ETH_ADDRESS,
    TEST_ETH_PRIVATE_KEY,
    TEST_TREASURY,
    _escrow_address,
    _install_chain_stubs,
    _lock_tx,
    _sealed_sweep_tx,
)
from wallet_app.bridge import bridge_withdraw_monitor as wdm
from wallet_app.bridge import sell_escrow_monitor as sellmon
from wallet_app.bridge import sell_escrow_settlement as ses
from wallet_app.bridge.bridge_db import get_sell_lock_by_ait_tx_hash, init_db

LOCK = "0x" + "bb" * 32


@pytest.fixture
def sell_env(tmp_path, monkeypatch):
    """Mirror of the sell-monitor harness environment — same key slot,
    same env surface, same stub installer (kept deliberately in lockstep
    with test_sell_escrow_monitor.sell_env)."""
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
    }
    _install_chain_stubs(monkeypatch, state)

    from unittest.mock import patch

    with patch("wallet_app.bridge.bridge_db.DB_PATH", str(db_path)):
        init_db()
        state["escrow"] = escrow
        yield state


async def _orphan_past_window(sell_env):
    """Drive one poll to orphan the lock, then age past the orphan window —
    the exact pre-refund position of the audit's restored row."""
    sell_env["transfers"] = [_lock_tx(None, tx_hash=LOCK, height=100)]
    sell_env["chain_height"] = 100
    await sellmon.poll_sells_once()
    assert get_sell_lock_by_ait_tx_hash(LOCK)["status"] == "orphaned"
    sell_env["chain_height"] = 300  # past SELL_LOCK_ORPHAN_BLOCKS=150


@pytest.mark.asyncio
async def test_p1_settled_lock_orphan_refund_held_not_paid(sell_env):
    """The defect verbatim: the lock was SETTLED pre-restore (sealed outflow
    to treasury carrying this lock's sell_ref). The orphan path must never
    refund — the row holds for operator reconciliation and the alert is
    critical."""
    await _orphan_past_window(sell_env)
    # the restore-era chain truth: the settlement outflow exists
    sell_env["transfers"] = [_sealed_sweep_tx(sell_ref=LOCK, to=TEST_TREASURY, ait=Decimal("10"), nonce=0)]
    await sellmon.poll_sells_once()
    assert sell_env["ait_sends"] == [], (
        f"DOUBLE PAYMENT — orphan refund broadcast although the lock is settled on chain: {sell_env['ait_sends']}"
    )
    row = get_sell_lock_by_ait_tx_hash(LOCK)
    assert row["status"] == "needs_review_sweep", f"a settled-then-orphaned lock must hold for review, got {row['status']}"


@pytest.mark.asyncio
async def test_p2_refunded_lock_adopted_not_repaid(sell_env):
    """Already refunded pre-restore: the sealed outflow to the SHOP is this
    row's own refund — adopt it, never broadcast a second."""
    await _orphan_past_window(sell_env)
    sell_env["transfers"] = [_sealed_sweep_tx(sell_ref=LOCK, to=SHOP_AIT, ait=Decimal("10"), nonce=0)]
    await sellmon.poll_sells_once()
    assert sell_env["ait_sends"] == [], "second refund broadcast although the refund is sealed on chain"
    row = get_sell_lock_by_ait_tx_hash(LOCK)
    assert row["status"] == "refunded", f"the row should adopt chain truth as refunded, got {row['status']}"


@pytest.mark.asyncio
async def test_p3_clean_chain_orphan_refund_proceeds(sell_env):
    """Both-ways control: a genuinely unprocessed orphan lock is refunded
    exactly once, exactly as before."""
    await _orphan_past_window(sell_env)
    sell_env["transfers"] = []  # clean chain — nothing ever happened
    await sellmon.poll_sells_once()
    assert len(sell_env["ait_sends"]) == 1, "a genuine orphan must still be refunded"
    assert sell_env["ait_sends"][0]["to"] == SHOP_AIT


@pytest.mark.asyncio
async def test_p4_scan_failure_fails_closed(sell_env, monkeypatch):
    """The scan cannot prove absence — never sign."""
    await _orphan_past_window(sell_env)

    async def _boom(address):
        raise RuntimeError("node unreachable")

    monkeypatch.setattr(ses, "_fetch_transfers_scan", _boom)
    sell_env["transfers"] = []
    await sellmon.poll_sells_once()
    assert sell_env["ait_sends"] == [], "signed a sweep with the scan inconclusive — fail-open"
    row = get_sell_lock_by_ait_tx_hash(LOCK)
    assert row["status"] in ("orphaned", "refunding") and row["status"] != "refunded"


@pytest.mark.asyncio
async def test_p5_unsealed_outflow_defers(sell_env):
    """A reference-carrying outflow with no block_height may still land —
    inconclusive, not proof of absence."""
    await _orphan_past_window(sell_env)
    unsealed = _sealed_sweep_tx(sell_ref=LOCK, to=SHOP_AIT, ait=Decimal("10"), nonce=0)
    unsealed["block_height"] = None
    unsealed["status"] = "pending"
    sell_env["transfers"] = [unsealed]
    await sellmon.poll_sells_once()
    assert sell_env["ait_sends"] == [], "signed fresh although a reference-carrying outflow sits unsealed"
