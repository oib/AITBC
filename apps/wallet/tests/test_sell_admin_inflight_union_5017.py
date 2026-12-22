"""#5017 — sell_admin requeue/sweep-now ignored exchange-lane in-flight sweeps.

Both escrow sweep lanes draw nonces from the same account; serialization
must hold across lanes AND across processes (sweep-now signs in its own
process, so the asyncio lock cannot protect it). The fix: the inflight
union check moves INSIDE the database write that stores the signed intent
(``BEGIN IMMEDIATE`` + two-table union + CAS), mirroring #3371's operator
path. The read-side pre-checks stay as operator-facing UX only.

Pin matrix:
- P1  requeue refuses while an EXCHANGE row is settling/refunding (the
  auditor's exact repro: pre-fix rc 0, both lanes in flight at nonce 7)
- P2  interleaving: the exchange sweep enters flight AFTER the requeue
  pre-check read — the atomic guard inside the write still refuses
- P3  sell-lane sweep cross-process interleaving: an exchange row enters
  flight mid-sweep (after the in-process check) — no intent, no broadcast
- P4  exchange-lane sweep cross-process interleaving — symmetric
- P5  exchange leg-2 continuation: the row's own in-flight status is
  self-excluded, but a SECOND in-flight row still blocks the write
- P6  primitive verdict: the guarded sell write returns the blocker
  (lane/id/status) and writes nothing
- P7  control: requeue proceeds when nothing is in flight (both ways)
- P8  control: a sell-lane in-flight sweep blocks requeue (both ways —
  pre-existing coverage must not regress)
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
from aitbc.utils import ait_to_units
from wallet_app.bridge import bridge_db
from wallet_app.bridge import bridge_withdraw_monitor as wdm
from wallet_app.bridge import exchange_settlement_driver as esd
from wallet_app.bridge import exchange_settlement_monitor as esm
from wallet_app.bridge import sell_admin
from wallet_app.bridge import sell_escrow_monitor as sellmon
from wallet_app.bridge.bridge_db import (
    get_exchange_settlement,
    get_sell_lock_by_ait_tx_hash,
    init_db,
    insert_exchange_settlement,
    insert_sell_lock,
    update_exchange_settlement,
    update_exchange_settlement_inflight_guarded,
    update_sell_lock_status,
    update_sell_lock_status_inflight_guarded,
)

TEST_ESCROW_KEY = "0x" + "22" * 32
_ESCROW_PASSWORD = "test-escrow-pass"
TEST_TREASURY = "0x3333333333333333333333333333333333333333"
BUYER_AIT = "0x4444444444444444444444444444444444444444"
SELLER_AIT = "0x5555555555555555555555555555555555555555"
SELLER_ETH = "0xCf1719140054AB3fD52ce8aa3128dec9317426E3"
TEST_ETH_PRIVATE_KEY = "0x" + "11" * 32
TEST_ETH_ADDRESS = "0x19E7E376E7C213B7E7e7e46cc70A5dD086DAff2A"
LOCK_HASH = "0x" + "ab" * 32
_SIG = "de" * 65


def _escrow_address() -> str:
    from eth_keys import keys as eth_keys

    return eth_keys.PrivateKey(bytes.fromhex("22" * 32)).public_key.to_checksum_address()


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Combined 5017 harness: both lane tables in one throwaway bridge.db,
    escrow key configured, chain/broadcast seams stubbed — close enough to
    the monitor harnesses that both lanes' real sweep paths run."""
    bridge_db_path = tmp_path / "bridge.db"
    exchange_db_path = tmp_path / "exchange.db"
    escrow = _escrow_address()

    wallet_file = tmp_path / "escrow.json"
    wallet_file.write_text(json.dumps({"address": escrow, "private_key": encrypt_value(TEST_ESCROW_KEY, _ESCROW_PASSWORD)}))
    wallet_file.chmod(0o600)
    cred_dir = tmp_path / "creds"
    cred_dir.mkdir()
    (cred_dir / "sell-escrow-pass").write_text(_ESCROW_PASSWORD + "\n")
    env_file = tmp_path / "ops.env"
    env_file.write_text("# test env\n")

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

    async def _coro(value):
        return value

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
    }

    monkeypatch.setattr(wdm, "_eth_balance", lambda address: _coro(state["eth_balance"]))
    monkeypatch.setattr(wdm, "_eth_gas_price", lambda: _coro(1_000_000_000))
    monkeypatch.setattr(wdm, "_eth_nonce", lambda address: _coro(7))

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

    async def _fetch_tx(tx_hash: str) -> dict | None:
        return {"tx_hash": tx_hash, "status": "confirmed", "block_height": 1, "block_hash": None}

    async def _height() -> int:
        return int(state["chain_height"])

    async def _post_event(cfg: esm.ExchangeCfg, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        state["posts"].append(dict(payload))
        return 200, {"ok": True}

    monkeypatch.setattr(wdm, "_broadcast_release_tx", _broadcast)
    monkeypatch.setattr(sellmon, "_broadcast_ait_tx", _ait_broadcast)
    monkeypatch.setattr(sellmon, "_account_view", _account_view)
    monkeypatch.setattr(sellmon, "_fetch_transfers_scan", _transfers)
    monkeypatch.setattr(sellmon, "_fetch_escrow_below", _no_escrow_below)
    monkeypatch.setattr(sellmon, "_fetch_tx_by_hash", _fetch_tx)
    monkeypatch.setattr(sellmon, "_chain_height", _height)
    monkeypatch.setattr(esm, "_post_event", _post_event)
    monkeypatch.setattr(esm, "_db_initialized", False)
    monkeypatch.setattr(esm, "_exchange_polling_enabled", True)

    state["real_account_view"] = _account_view
    with patch("wallet_app.bridge.bridge_db.DB_PATH", str(bridge_db_path)):
        init_db()
        from apps.exchange.simple_exchange import db as exchange_db_mod

        exchange_db_mod.init_db()
        state["escrow"] = escrow
        state["exchange_db"] = str(exchange_db_path)
        state["env_file"] = env_file
        state["db_path"] = bridge_db_path
        yield state


def _blob(ait_tx_hash: str, nonce: int, *, reason: str = "sell_settle", to: str = TEST_TREASURY) -> str:
    return json.dumps(
        {
            "type": "TRANSFER",
            "chain_id": "ait-testnet",
            "from": _escrow_address(),
            "to": to,
            "amount": ait_to_units(Decimal("5")),
            "fee": ait_to_units(Decimal("0.01")),
            "nonce": nonce,
            "payload": {"amount": ait_to_units(Decimal("5")), "sell_ref": ait_tx_hash, "reason": reason},
            "signature": _SIG,
        }
    )


def _review_lock(tx: str = LOCK_HASH, nonce: int = 7) -> str:
    """The auditor's parked row: needs_review_sweep carrying a parseable
    settle-lane intent blob at ``nonce``."""
    insert_sell_lock(
        ait_tx_hash=tx,
        shop_ait_address=SELLER_AIT,
        shop_eth_address=SELLER_ETH,
        amount_ait=Decimal("5"),
        eth_amount=None,
        quote_id=None,
        status="needs_review_sweep",
        locked_height=1,
    )
    update_sell_lock_status(tx, "needs_review_sweep", escrow_out_nonce=nonce, escrow_out_tx=_blob(tx, nonce))
    return tx


def _exchange_inflight(ref_id: int = 1, status: str = "settling", nonce: int = 7) -> str:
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
        lock_tx_hash="0x" + "00" * 32,
    )
    assert sid
    update_exchange_settlement(sid, status, escrow_out_nonce=nonce, escrow_out_tx="{}")
    return sid


def _sell_inflight(tx: str = "0x" + "cd" * 32, nonce: int = 7) -> str:
    insert_sell_lock(
        ait_tx_hash=tx,
        shop_ait_address=SELLER_AIT,
        shop_eth_address=SELLER_ETH,
        amount_ait=Decimal("1"),
        eth_amount=None,
        quote_id=None,
        status="settling",
        locked_height=1,
    )
    update_sell_lock_status(tx, "settling", escrow_out_nonce=nonce, escrow_out_tx="{}")
    return tx


def _args(**over) -> argparse.Namespace:
    base = {"ait_tx_hash": LOCK_HASH, "confirm": True, "note": "n", "operator": None, "lane": None, "reason": None}
    base.update(over)
    return argparse.Namespace(**base)


def _requeue(tx: str = LOCK_HASH) -> int:
    return asyncio.run(sell_admin._cmd_requeue(bridge_db, sellmon, _args(ait_tx_hash=tx)))


# --- P1: the auditor's exact repro — requeue must refuse while an exchange
# row is in flight --------------------------------------------------------


@pytest.mark.parametrize("ex_status", ["settling", "refunding"])
def test_p1_requeue_refuses_with_exchange_inflight(env, ex_status):
    _exchange_inflight(1, status=ex_status, nonce=7)
    tx = _review_lock(nonce=7)
    rc = _requeue(tx)
    row = get_sell_lock_by_ait_tx_hash(tx)
    print("rc", rc, "status", row["status"])
    assert rc == 1
    assert row["status"] == "needs_review_sweep"


# --- P2: the race the pre-check cannot close — the exchange sweep enters
# flight AFTER the pre-check read. Simulated faithfully by blanking the
# read-side seam while the row sits in the DB: the atomic guard inside the
# write must be what refuses. ----------------------------------------------


@pytest.mark.parametrize("ex_status", ["settling", "refunding"])
def test_p2_requeue_atomic_guard_closes_post_check_race(env, ex_status, monkeypatch):
    _exchange_inflight(1, status=ex_status, nonce=7)
    tx = _review_lock(nonce=7)
    # The other process's write landed after the pre-check read — the read
    # seam reports clear though the ledger holds an in-flight sweep.
    monkeypatch.setattr(bridge_db, "exchange_escrow_inflight_blocker", lambda *a, **k: None)
    rc = _requeue(tx)
    row = get_sell_lock_by_ait_tx_hash(tx)
    print("rc", rc, "status", row["status"])
    assert rc == 1
    assert row["status"] == "needs_review_sweep"


# --- P3/P4: cross-process sweep interleavings — the sibling lane enters
# flight between the in-process check and the intent write. Injection at
# the account-view seam: the nonce read happens after the inflight check
# and before the write in both lanes. ---------------------------------------


def _inject_at_nonce_read(env, monkeypatch, inject):
    real_view = env["real_account_view"]
    done = {"fired": False}

    async def _view(address: str) -> tuple[int, Decimal]:
        if not done["fired"]:
            done["fired"] = True
            inject()
        return await real_view(address)

    monkeypatch.setattr(sellmon, "_account_view", _view)


@pytest.mark.asyncio
async def test_p3_sell_sweep_defers_when_exchange_enters_flight_mid_sweep(env, monkeypatch):
    sell_tx = "0x" + "a1" * 32
    assert insert_sell_lock(
        ait_tx_hash=sell_tx,
        shop_ait_address=SELLER_AIT,
        shop_eth_address=SELLER_ETH,
        amount_ait=Decimal("1"),
        status="released",
    )
    sell_row = get_sell_lock_by_ait_tx_hash(sell_tx)
    sell_cfg = sellmon._sell_config()
    _inject_at_nonce_read(env, monkeypatch, lambda: _exchange_inflight(1, status="settling", nonce=7))
    outcome = await sellmon._escrow_sweep(
        sell_cfg, sell_row, sell_cfg.treasury_address, "sell_settle", "settling", "queued_fee_settle"
    )
    fresh = get_sell_lock_by_ait_tx_hash(sell_tx)
    print("outcome", outcome, "status", fresh["status"], "broadcasts", len(env["ait_sends"]))
    assert outcome == "deferred"
    assert fresh["status"] == "released"
    assert fresh["escrow_out_nonce"] is None
    assert env["ait_sends"] == []


@pytest.mark.asyncio
async def test_p4_exchange_sweep_defers_when_sell_enters_flight_mid_sweep(env, monkeypatch):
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
        lock_tx_hash="0x" + "00" * 32,
    )
    assert sid
    update_exchange_settlement(sid, "released")
    ex_row = get_exchange_settlement("trade", 1)
    ex_cfg = esm._exchange_config()
    ex_sweep_row = {**ex_row, "status": "settling"}
    _inject_at_nonce_read(env, monkeypatch, lambda: _sell_inflight(nonce=7))
    outcome = await esd._escrow_sweep(ex_cfg, ex_sweep_row, "settling", "queued_fee_settle", expected_status="released")
    fresh = get_exchange_settlement("trade", 1)
    print("outcome", outcome, "status", fresh["status"], "broadcasts", len(env["ait_sends"]))
    assert outcome == "deferred"
    assert fresh["status"] == "released"
    assert fresh["escrow_out_nonce"] is None
    assert env["ait_sends"] == []


# --- P5: exchange leg-2 continuation — the row's OWN in-flight status is
# self-excluded; a second in-flight row still blocks. ------------------------


def test_p5_leg2_write_self_excludes_own_row(env):
    sid = _exchange_inflight(1, status="settling", nonce=3)
    verdict, blocker = update_exchange_settlement_inflight_guarded(
        sid,
        "settling",
        escrow_out_nonce=4,
        escrow_out_tx="{}",
        expected_statuses={"settling"},
    )
    print("verdict", verdict, "blocker", blocker)
    assert verdict == "ok"
    assert blocker is None


def test_p5b_leg2_write_refuses_second_inflight_row(env):
    sid = _exchange_inflight(1, status="settling", nonce=3)
    _exchange_inflight(2, status="settling", nonce=4)
    verdict, blocker = update_exchange_settlement_inflight_guarded(
        sid,
        "settling",
        escrow_out_nonce=5,
        escrow_out_tx="{}",
        expected_statuses={"settling"},
    )
    row = get_exchange_settlement("trade", 1)
    print("verdict", verdict, "blocker", blocker, "nonce still", row["escrow_out_nonce"])
    assert verdict == "inflight"
    assert blocker is not None
    assert row["escrow_out_nonce"] == 3  # leg-2 write landed nothing


# --- P6: primitive verdict shape — the blocker names the lane/row/status. --


@pytest.mark.parametrize("ex_status", ["settling", "refunding"])
def test_p6_guarded_write_reports_exchange_blocker(env, ex_status):
    _exchange_inflight(1, status=ex_status, nonce=7)
    tx = _review_lock(nonce=7)
    verdict, blocker = update_sell_lock_status_inflight_guarded(
        tx, "settling", sweep_rebroadcasts=0, expected_statuses={"needs_review_sweep"}
    )
    row = get_sell_lock_by_ait_tx_hash(tx)
    print("verdict", verdict, "blocker", blocker)
    assert verdict == "inflight"
    assert blocker["lane"] == "exchange"
    assert blocker["status"] == ex_status
    assert row["status"] == "needs_review_sweep"


def test_p6b_guarded_write_reports_sell_blocker(env):
    other = _sell_inflight(nonce=7)
    tx = _review_lock(nonce=8)
    verdict, blocker = update_sell_lock_status_inflight_guarded(
        tx, "settling", sweep_rebroadcasts=0, expected_statuses={"needs_review_sweep"}
    )
    print("verdict", verdict, "blocker", blocker)
    assert verdict == "inflight"
    assert blocker["lane"] == "sell"
    assert blocker["id"] == other


# --- P7/P8: controls --------------------------------------------------------


def test_p7_control_requeue_proceeds_with_nothing_inflight(env):
    tx = _review_lock(nonce=7)
    env["escrow_nonce"] = 8  # the recorded nonce is consumed — requeue's honesty gate
    rc = _requeue(tx)
    row = get_sell_lock_by_ait_tx_hash(tx)
    print("rc", rc, "status", row["status"])
    assert rc == 0
    assert row["status"] == "settling"


def test_p8_control_sell_inflight_still_blocks_requeue(env):
    _sell_inflight(nonce=7)
    tx = _review_lock(nonce=8)
    rc = _requeue(tx)
    row = get_sell_lock_by_ait_tx_hash(tx)
    print("rc", rc, "status", row["status"])
    assert rc == 1
    assert row["status"] == "needs_review_sweep"
