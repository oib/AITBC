"""#5151 — write-off proved absence with a node still catching up.

Follow-up to #5016: repeating the lock probe three times does not help
when the node is behind — it answers 404 for every lock sealed above its
height, three times in a row, 4 seconds apart while one block takes ~70s.
`write-off` took that as proof, wrote the row terminal `failed`, released
the buyer's ETH on the exchange mirror and stranded the seller's escrowed
AIT. The monitor lanes have the same gap across their 30s polls (there
the row is only parked for an operator).

The fix: absence evidence is only as good as the witness's sync state.
The node's newest sealed block is age-checked against the wall clock —
a synced node's tip is never much older than one block interval, so a
stale tip means the node is still catching up (or the chain has stalled —
either way it cannot witness absence). Write-off refuses while the tip is
stale; the monitor lanes discount absence entirely during staleness — no
counting, no verdicts.

Pin matrix:
- P1  write-off refuses on consistent 404s while the node tip is stale —
  the auditor's exact repro (node at height 4000, lock sealed in 5000)
- P2  write-off proceeds on consistent absence with a FRESH tip — the
  legitimate reorg keeps its exit (control)
- P3  write-off refuses when the tip block is unreadable — an
  incompetent witness never satisfies the proof (fail-closed)
- P4  exchange driver: absences during staleness never count toward the
  reorg verdict; once the tip freshens the count can still accumulate
- P5  sell lane: same discount in _check_inbound_lock — three stale
  absences verdict nothing
- P6  control: fresh-tip absence counts exactly as before (wait, wait,
  reorged) — the #5016 repetition rule is unchanged for competent nodes
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from aitbc.security.encryption import encrypt_value
from wallet_app.bridge import bridge_db
from wallet_app.bridge import bridge_withdraw_monitor as wdm
from wallet_app.bridge import exchange_settlement_admin as admin
from wallet_app.bridge import exchange_settlement_driver as esd
from wallet_app.bridge import exchange_settlement_monitor as esm
from wallet_app.bridge import sell_escrow_monitor as sellmon
from wallet_app.bridge import sell_escrow_settlement as ses
from wallet_app.bridge.bridge_db import (
    get_exchange_settlement,
    init_db,
    insert_exchange_settlement,
)
from wallet_app.utc_time import utc_now

TEST_ESCROW_KEY = "0x" + "22" * 32
_ESCROW_PASSWORD = "test-escrow-pass"
TEST_TREASURY = "0x3333333333333333333333333333333333333333"
BUYER_AIT = "0x4444444444444444444444444444444444444444"
SELLER_AIT = "0x5555555555555555555555555555555555555555"
SELLER_ETH = "0xCf1719140054AB3fD52ce8aa3128dec9317426E3"
TEST_ETH_PRIVATE_KEY = "0x" + "11" * 32
TEST_ETH_ADDRESS = "0x19E7E376E7C213B7E7e7e46cc70A5dD086DAff2A"
LOCK = "0x" + "aa" * 32


def _escrow_address() -> str:
    from eth_keys import keys as eth_keys

    return eth_keys.PrivateKey(bytes.fromhex("22" * 32)).public_key.to_checksum_address()


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """5151 harness: throwaway bridge+exchange DBs, chain seams stubbed,
    plus the node-tip seam — ``state['tip_age_s']`` is how old the node's
    newest sealed block pretends to be (None = the tip read fails)."""
    bridge_db_path = tmp_path / "bridge.db"
    exchange_db_path = tmp_path / "exchange.db"
    escrow = _escrow_address()

    wallet_file = tmp_path / "escrow.json"
    wallet_file.write_text(json.dumps({"address": escrow, "private_key": encrypt_value(TEST_ESCROW_KEY, _ESCROW_PASSWORD)}))
    wallet_file.chmod(0o600)
    cred_dir = tmp_path / "creds"
    cred_dir.mkdir()
    (cred_dir / "sell-escrow-pass").write_text(_ESCROW_PASSWORD + "\n")

    monkeypatch.setenv("BRIDGE_ENABLED", "true")
    monkeypatch.setenv("EXCHANGE_SETTLEMENT_ENABLED", "true")
    monkeypatch.setenv("BLOCKCHAIN_MODE", "hub")
    monkeypatch.setenv("EXCHANGE_API_KEY", "test-internal-key")
    monkeypatch.setenv("EXCHANGE_INTERNAL_URL", "http://127.0.0.1:9")
    monkeypatch.setenv("EXCHANGE_DATABASE_URL", f"sqlite:///{exchange_db_path}")
    monkeypatch.setenv("AIT_SELL_ESCROW", escrow)
    monkeypatch.setenv("SELL_ESCROW_WALLET_PATH", str(wallet_file))
    monkeypatch.delenv("SELL_ESCROW_CREDENTIAL_FILE", raising=False)
    monkeypatch.setenv("CREDENTIALS_DIRECTORY", str(cred_dir))
    monkeypatch.setenv("SELL_TREASURY_ADDRESS", TEST_TREASURY)
    monkeypatch.setenv("SELL_ESCROW_ENABLED", "true")
    monkeypatch.setenv("CHAIN_ID", "ait-testnet")
    monkeypatch.setenv("BLOCKCHAIN_RPC_URL", "http://localhost:0")
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    monkeypatch.setattr(sellmon, "_check_key_slot_file", lambda *a, **k: None)
    monkeypatch.setattr(wdm, "BRIDGE_ENABLED", True)
    monkeypatch.setattr(wdm, "BLOCKCHAIN_RPC_URL", "http://localhost:0")

    state: dict[str, Any] = {
        "chain_height": 4000,
        "tip_age_s": 5.0,
        "canonical_txs": {},
    }

    async def _fetch_tx(tx_hash: str) -> dict | None:
        return state["canonical_txs"].get(tx_hash)

    async def _height() -> int:
        return int(state["chain_height"])

    async def _block_at(height: int) -> dict | None:
        age = state["tip_age_s"]
        if age is None:
            raise ConnectionError("tip unreadable")
        seal = utc_now() - timedelta(seconds=float(age))
        return {"height": int(height), "hash": "0x" + "cc" * 32, "timestamp": seal.isoformat()}

    monkeypatch.setattr(sellmon, "_fetch_tx_by_hash", _fetch_tx)
    monkeypatch.setattr(sellmon, "_chain_height", _height)
    monkeypatch.setattr(sellmon, "_fetch_block_by_height", _block_at)
    monkeypatch.setattr(esm, "_db_initialized", False)
    monkeypatch.setattr(admin, "_WRITE_OFF_PROOF_INTERVAL_S", 0, raising=False)
    if hasattr(esd, "_inbound_absent_counts"):
        esd._inbound_absent_counts.clear()
    if hasattr(ses, "_inbound_absent_counts"):
        ses._inbound_absent_counts.clear()

    with patch("wallet_app.bridge.bridge_db.DB_PATH", str(bridge_db_path)):
        init_db()
        from apps.exchange.simple_exchange import db as exchange_db_mod

        exchange_db_mod.init_db()
        state["escrow"] = escrow
        yield state
    if hasattr(esd, "_inbound_absent_counts"):
        esd._inbound_absent_counts.clear()
    if hasattr(ses, "_inbound_absent_counts"):
        ses._inbound_absent_counts.clear()


def _trade(status: str = "locked") -> str:
    sid = insert_exchange_settlement(
        "trade",
        1,
        buy_order_id=10,
        sell_order_id=20,
        buyer_address=BUYER_AIT,
        seller_address=SELLER_AIT,
        seller_eth_address=SELLER_ETH,
        amount_ait=Decimal("10"),
        eth_amount=Decimal("0.001"),
        fee_ait=Decimal("0.05"),
        lock_tx_hash=LOCK,
    )
    assert sid
    return sid


def _run_write_off(ref: str) -> int:
    args = argparse.Namespace(ref=ref, reason="test", note="n", operator="op", confirm=True)
    return asyncio.run(admin._cmd_write_off(bridge_db, args))


# --- P1: the auditor's repro — consistent 404s, stale tip, refuse -----------


def test_p1_write_off_refuses_consistent_absence_on_stale_tip(env):
    sid = _trade()
    env["canonical_txs"] = {LOCK: None}  # the node 404s the lock at every probe
    env["tip_age_s"] = 1000.0  # a node ~14 blocks behind the chain tip
    rc = _run_write_off(sid)
    row = get_exchange_settlement("trade", 1)
    print("rc", rc, "status", row["status"])
    assert rc == 1
    assert row["status"] == "locked"


def test_p1b_write_off_refuses_marginally_stale_tip(env):
    sid = _trade()
    env["canonical_txs"] = {LOCK: None}
    env["tip_age_s"] = float(getattr(sellmon, "_NODE_TIP_MAX_BLOCK_AGE_S", 180.0)) + 1.0
    rc = _run_write_off(sid)
    row = get_exchange_settlement("trade", 1)
    print("rc", rc, "status", row["status"])
    assert rc == 1
    assert row["status"] == "locked"


# --- P2/P3: controls ----------------------------------------------------------


def test_p2_control_fresh_tip_consistent_absence_proceeds(env):
    sid = _trade()
    env["canonical_txs"] = {LOCK: None}
    env["tip_age_s"] = 10.0  # a synced node — the absence evidence is competent
    rc = _run_write_off(sid)
    row = get_exchange_settlement("trade", 1)
    print("rc", rc, "status", row["status"])
    assert rc == 0
    assert row["status"] == "failed"


def test_p3_write_off_refuses_when_tip_unreadable(env):
    sid = _trade()
    env["canonical_txs"] = {LOCK: None}
    env["tip_age_s"] = None  # the tip read itself fails
    rc = _run_write_off(sid)
    row = get_exchange_settlement("trade", 1)
    print("rc", rc, "status", row["status"])
    assert rc == 1
    assert row["status"] == "locked"


# --- P4: exchange driver discounts absence during staleness -------------------


@pytest.mark.asyncio
async def test_p4_driver_absence_never_counts_while_tip_stale(env):
    env["canonical_txs"] = {LOCK: None}
    env["tip_age_s"] = 1000.0
    verdicts = []
    for _ in range(5):
        state, _ = await esd._inbound_lock_state(LOCK)
        verdicts.append(state)
    print("verdicts:", verdicts)
    assert verdicts == ["wait"] * 5
    assert esd._inbound_absent_counts.get(LOCK, 0) == 0


@pytest.mark.asyncio
async def test_p4b_driver_counts_once_tip_freshens(env):
    env["canonical_txs"] = {LOCK: None}
    env["tip_age_s"] = 1000.0
    for _ in range(3):
        await esd._inbound_lock_state(LOCK)
    env["tip_age_s"] = 10.0  # the node catches up — counting starts now
    verdicts = []
    for _ in range(3):
        state, _ = await esd._inbound_lock_state(LOCK)
        verdicts.append(state)
    print("verdicts after catch-up:", verdicts)
    assert verdicts == ["wait", "wait", "reorged"]


# --- P5: sell lane same discount ---------------------------------------------


@pytest.mark.asyncio
async def test_p5_sell_lane_absence_never_counts_while_tip_stale(env):
    env["canonical_txs"] = {LOCK: None}
    env["tip_age_s"] = 1000.0
    row = {"ait_tx_hash": LOCK}
    verdicts = []
    for _ in range(5):
        state, _ = await ses._check_inbound_lock(row)
        verdicts.append(state)
    print("verdicts:", verdicts)
    assert verdicts == ["wait"] * 5
    assert ses._inbound_absent_counts.get(LOCK, 0) == 0


# --- P6: fresh-tip control — the #5016 repetition rule unchanged --------------


@pytest.mark.asyncio
async def test_p6_control_fresh_tip_counts_absences(env):
    env["canonical_txs"] = {LOCK: None}
    env["tip_age_s"] = 10.0
    verdicts = []
    for _ in range(3):
        state, _ = await esd._inbound_lock_state(LOCK)
        verdicts.append(state)
    print("verdicts:", verdicts)
    assert verdicts == ["wait", "wait", "reorged"]
