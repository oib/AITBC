"""#5016 — the exchange lane treated one 404 as proof a lock is gone.

`_inbound_lock_state` returned `reorged` on the FIRST missing answer while
the sell lane has required three consecutive absent polls since #3347.
One transient 404 (restarting/lagging node, RPC flakiness) parked sweep
rows in needs_review_sweep — or worse, satisfied write-off's proof gate,
writing the row terminal `failed` and stranding the seller's escrowed AIT.

The fix: the driver requires _INBOUND_ABSENT_POLLS consecutive absences
before the reorg verdict (any reappearance resets the count), and write-off
— a one-shot command the monitor's poll cadence cannot accumulate for —
repeats the raw probe inside the command, gated on a readable chain head.

Pin matrix:
- P1  one 404 changes nothing: the primitive waits, and a sweep-eligible
  row is deferred — never parked — on a single absence
- P2  three consecutive absences earn the verdict: the primitive returns
  reorged and the sweep parks needs_review_sweep (the auditor's second pin)
- P3  absence counter resets on reappearance — a 404-404-present-404
  sequence never verdicts, and the count starts over
- P4  write-off refuses when the lock reappears mid-probe (the auditor's
  third pin: refuses on what is ultimately a single transient 404)
- P5  write-off proceeds when every probe agrees the lock is absent —
  the legitimate reorg case keeps its exit
- P6  write-off refuses on a sealed lock (control, both ways)
- P7  write-off refuses when a probe errors — an RPC failure is not proof
- P8  write-off proceeds on consistent sealed-FAILED answers — the lock
  applied nothing, deterministic chain content keeps the exit honest
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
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
from wallet_app.bridge.bridge_db import (
    get_exchange_settlement,
    init_db,
    insert_exchange_settlement,
    update_exchange_settlement,
)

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


def _canonical_fetch_stub(state: dict[str, Any]):
    """The lock-probe seam: scripted per-probe answers first (None = 404,
    dict = canonical view, 'raise' = RPC error), then canonical_txs, then
    the default deep-sealed view."""

    async def _fetch_tx(tx_hash: str) -> dict | None:
        script = state.get("canonical_script") or []
        if script:
            answer = script.pop(0)
            if answer == "raise":
                raise ConnectionError("node restarting")
            return answer
        canon = state.get("canonical_txs", {})
        if tx_hash in canon:
            return canon[tx_hash]
        return {"tx_hash": tx_hash, "status": "confirmed", "block_height": 1, "block_hash": None}

    return _fetch_tx


def _stub_chain_seams(monkeypatch: pytest.MonkeyPatch, state: dict[str, Any]) -> None:
    """Broadcast/account/scan/height/post seams driven by ``state`` — module
    level so the fixture body stays a linear setup (c901)."""

    async def _coro(value):
        return value

    async def _broadcast(raw: str) -> str:
        state["eth_sends"].append(raw)
        return "0x" + "ee" * 32

    async def _ait_broadcast(tx: dict) -> str:
        state["ait_sends"].append(tx)
        return "0x" + "ff" * 32

    async def _account_view(address: str) -> tuple[int, Decimal]:
        return int(state["escrow_nonce"]), Decimal(str(state["escrow_balance"]))

    async def _transfers(address: str, limit: int = 0) -> list[dict]:
        return list(state["transfers"])

    async def _no_escrow_below(address: str, before_id: int) -> list[dict]:
        return []

    async def _height() -> int:
        return int(state["chain_height"])

    async def _block_at(height: int) -> dict | None:
        from wallet_app.utc_time import utc_now

        return {"height": int(height), "hash": "0x" + "cc" * 32, "timestamp": utc_now().isoformat()}

    async def _post_event(cfg: esm.ExchangeCfg, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        state["posts"].append(dict(payload))
        return 200, {"ok": True}

    monkeypatch.setattr(wdm, "_eth_balance", lambda address: _coro(state["eth_balance"]))
    monkeypatch.setattr(wdm, "_eth_gas_price", lambda: _coro(1_000_000_000))
    monkeypatch.setattr(wdm, "_eth_nonce", lambda address: _coro(7))
    monkeypatch.setattr(wdm, "_broadcast_release_tx", _broadcast)
    monkeypatch.setattr(sellmon, "_broadcast_ait_tx", _ait_broadcast)
    monkeypatch.setattr(sellmon, "_account_view", _account_view)
    monkeypatch.setattr(sellmon, "_fetch_transfers_scan", _transfers)
    monkeypatch.setattr(sellmon, "_fetch_escrow_below", _no_escrow_below)
    monkeypatch.setattr(sellmon, "_fetch_tx_by_hash", _canonical_fetch_stub(state))
    monkeypatch.setattr(sellmon, "_chain_height", _height)
    monkeypatch.setattr(sellmon, "_fetch_block_by_height", _block_at)
    monkeypatch.setattr(esm, "_post_event", _post_event)


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """5016 harness: throwaway bridge+exchange DBs, escrow configured, chain
    seams stubbed. ``state['canonical_script']`` optionally scripts the
    per-probe answers of the lock probe (list entries: None = 404, dict =
    canonical tx view, 'raise' = RPC error); falls back to canonical_txs /
    the default sealed view when the script runs out."""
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
    monkeypatch.setattr(wdm, "ETH_WALLET_ADDRESS", TEST_ETH_ADDRESS)
    monkeypatch.setattr(wdm, "ETH_WALLET_PRIVATE_KEY", TEST_ETH_PRIVATE_KEY)
    monkeypatch.setattr(wdm, "BRIDGE_ADMIN_PRIVATE_KEY", "")
    monkeypatch.setattr(wdm, "ETH_WITHDRAW_GAS", "")
    monkeypatch.setattr(wdm, "BLOCKCHAIN_RPC_URL", "http://localhost:0")

    state: dict[str, Any] = {
        "posts": [],
        "eth_sends": [],
        "ait_sends": [],
        "transfers": [],
        "escrow_nonce": 0,
        "escrow_balance": Decimal("1000"),
        "chain_height": 1000,
        "receipts": {},
        "nonces": {"latest": 0, "pending": 0},
        "eth_balance": Decimal("0.1"),
        "canonical_txs": {},
        "canonical_script": [],
    }

    _stub_chain_seams(monkeypatch, state)
    monkeypatch.setattr(esm, "_db_initialized", False)
    monkeypatch.setattr(esm, "_exchange_polling_enabled", True)
    monkeypatch.setattr(admin, "_WRITE_OFF_PROOF_INTERVAL_S", 0, raising=False)
    # #5016 counter hygiene: absence evidence must never leak across tests.
    # (getattr so the pre-fix matrix — where the counter does not exist —
    # still drives the pins instead of erroring in the fixture.)
    if hasattr(esd, "_inbound_absent_counts"):
        esd._inbound_absent_counts.clear()

    with patch("wallet_app.bridge.bridge_db.DB_PATH", str(bridge_db_path)):
        init_db()
        from apps.exchange.simple_exchange import db as exchange_db_mod

        exchange_db_mod.init_db()
        state["escrow"] = escrow
        state["exchange_db"] = str(exchange_db_path)
        yield state
    if hasattr(esd, "_inbound_absent_counts"):
        esd._inbound_absent_counts.clear()


def _trade(ref_id: int = 1, status: str = "locked", lock: str = LOCK) -> str:
    sid = insert_exchange_settlement(
        "trade",
        ref_id,
        buy_order_id=10,
        sell_order_id=20,
        buyer_address=BUYER_AIT,
        seller_address=SELLER_AIT,
        seller_eth_address=SELLER_ETH,
        amount_ait=Decimal("10"),
        eth_amount=Decimal("0.001"),
        fee_ait=Decimal("0.05"),
        lock_tx_hash=lock,
    )
    assert sid
    if status != "locked":
        update_exchange_settlement(sid, status)
    return sid


def _write_off_args(ref: str, confirm: bool = True) -> argparse.Namespace:
    return argparse.Namespace(ref=ref, reason="test", note="n", operator="op", confirm=confirm)


def _run_write_off(ref: str) -> int:
    return asyncio.run(admin._cmd_write_off(bridge_db, _write_off_args(ref)))


# --- P1: one 404 changes nothing -------------------------------------------


@pytest.mark.asyncio
async def test_p1_single_absence_waits_primitive(env):
    env["canonical_txs"] = {LOCK: None}
    state, _ = await esd._inbound_lock_state(LOCK)
    print("first absent probe verdict:", state)
    assert state == "wait"


@pytest.mark.asyncio
async def test_p1b_single_absence_defers_sweep_never_parks(env):
    _trade(1, status="released")
    env["canonical_txs"] = {LOCK: None}
    row = get_exchange_settlement("trade", 1)
    cfg = esm._exchange_config()
    outcome = await esd._escrow_sweep(cfg, row, "settling", "queued_fee_settle", expected_status="released")
    fresh = get_exchange_settlement("trade", 1)
    print("outcome", outcome, "status", fresh["status"])
    assert outcome == "deferred"
    assert fresh["status"] == "released"
    assert env["ait_sends"] == []


# --- P2: repeated absences earn the verdict ---------------------------------


@pytest.mark.asyncio
async def test_p2_repeated_absences_verdict_reorged(env):
    env["canonical_txs"] = {LOCK: None}
    verdicts = []
    for _ in range(3):
        state, _ = await esd._inbound_lock_state(LOCK)
        verdicts.append(state)
    print("verdicts:", verdicts)
    assert verdicts == ["wait", "wait", "reorged"]


@pytest.mark.asyncio
async def test_p2b_repeated_absences_park_the_sweep_row(env):
    _trade(1, status="released")
    env["canonical_txs"] = {LOCK: None}
    cfg = esm._exchange_config()
    outcomes = []
    for _ in range(3):
        row = get_exchange_settlement("trade", 1)
        outcomes.append(await esd._escrow_sweep(cfg, row, "settling", "queued_fee_settle", expected_status="released"))
    fresh = get_exchange_settlement("trade", 1)
    print("outcomes", outcomes, "final status", fresh["status"])
    assert outcomes[:2] == ["deferred", "deferred"]
    assert outcomes[2] == "reorged"
    assert fresh["status"] == "needs_review_sweep"
    assert env["ait_sends"] == []


# --- P3: reappearance resets the count ---------------------------------------


@pytest.mark.asyncio
async def test_p3_reappearance_resets_absence_count(env):
    env["canonical_script"] = [None, None, {"tx_hash": LOCK, "status": "confirmed", "block_height": 1}, None, None]
    verdicts = []
    for _ in range(5):
        state, _ = await esd._inbound_lock_state(LOCK)
        verdicts.append(state)
    print("verdicts:", verdicts)
    # absent, absent, PRESENT (reset), absent(1), absent(2) — never reorged
    assert verdicts == ["wait", "wait", "ok", "wait", "wait"]


# --- P4-P8: write-off proof ---------------------------------------------------


def test_p4_write_off_refuses_when_lock_reappears_midprobe(env):
    sid = _trade(1, status="locked")
    env["canonical_script"] = [None, None, {"tx_hash": LOCK, "status": "confirmed", "block_height": 1}]
    rc = _run_write_off(sid)
    row = get_exchange_settlement("trade", 1)
    print("rc", rc, "status", row["status"])
    assert rc == 1
    assert row["status"] == "locked"


def test_p5_write_off_proceeds_on_consistent_absence(env):
    sid = _trade(1, status="locked")
    env["canonical_txs"] = {LOCK: None}
    rc = _run_write_off(sid)
    row = get_exchange_settlement("trade", 1)
    print("rc", rc, "status", row["status"])
    assert rc == 0
    assert row["status"] == "failed"


def test_p6_control_write_off_refuses_sealed_lock(env):
    sid = _trade(1, status="locked")
    # default stub: the lock is canonically sealed — write-off must refuse
    rc = _run_write_off(sid)
    row = get_exchange_settlement("trade", 1)
    print("rc", rc, "status", row["status"])
    assert rc == 1
    assert row["status"] == "locked"


def test_p7_write_off_refuses_on_probe_error(env):
    sid = _trade(1, status="locked")
    env["canonical_script"] = [None, "raise", None]
    rc = _run_write_off(sid)
    row = get_exchange_settlement("trade", 1)
    print("rc", rc, "status", row["status"])
    assert rc == 1
    assert row["status"] == "locked"


def test_p8_write_off_proceeds_on_consistent_sealed_failure(env):
    sid = _trade(1, status="locked")
    failed_sealed = {"tx_hash": LOCK, "status": "failed", "block_height": 12, "block_hash": "0x" + "bb" * 32}
    env["canonical_txs"] = {LOCK: failed_sealed}
    rc = _run_write_off(sid)
    row = get_exchange_settlement("trade", 1)
    print("rc", rc, "status", row["status"])
    assert rc == 0
    assert row["status"] == "failed"
