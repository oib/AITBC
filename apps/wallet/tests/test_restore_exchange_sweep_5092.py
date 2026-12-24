"""#5092 AUDIT-WALLET-RESTORED-LEDGER-PAYS-AGAIN-1 — exchange-lane restore
double-pay pins (audit cases 4-AIT-legs and 5).

The defect shapes, verbatim from the audit:
- case 5: order missing after a restore — the trade was fully settled,
  then the lock is refunded to the seller a second time.
- case 4 (AIT half): trade still open — buyer amount and fee swept again.

The chain truth is decidable: post-fix sweep envelopes carry
``payload.exs_lock`` — the lock's own tx hash, unique across any restore
boundary. Legacy envelopes carry only ``exs_ref`` (the settlement row id),
which a fresh post-restore row can collide with — legacy evidence is
hold-only, never adopt.

Harness mirrors the mature exchange-monitor fixture inline (the codebase
carries no cross-file fixture imports) — throwaway DBs, stubbed chain
seams, scripted ``transfers`` history, broadcasts captured.
"""

import json
import sqlite3
from decimal import Decimal
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from aitbc.security.encryption import encrypt_value
from aitbc.utils import ait_to_units
from wallet_app.bridge import bridge_withdraw_monitor as wdm
from wallet_app.bridge import exchange_settlement_driver as esd
from wallet_app.bridge import exchange_settlement_monitor as esm
from wallet_app.bridge import sell_escrow_monitor as sellmon
from wallet_app.bridge.bridge_db import (
    get_exchange_settlement,
    init_db,
    insert_exchange_settlement,
    update_exchange_settlement,
)

TEST_ETH_PRIVATE_KEY = "0x" + "11" * 32
TEST_ETH_ADDRESS = "0x19E7E376E7C213B7E7e7e46cc70A5dD086DAff2A"
TEST_ESCROW_KEY = "0x" + "22" * 32
_ESCROW_PASSWORD = "test-escrow-pass"
TEST_TREASURY = "0x3333333333333333333333333333333333333333"
BUYER_AIT = "0x4444444444444444444444444444444444444444"
SELLER_AIT = "0x5555555555555555555555555555555555555555"
SELLER_ETH = "0xCf1719140054AB3fD52ce8aa3128dec9317426E3"

LOCK = "0x" + "cc" * 32


def _exdb(env) -> sqlite3.Connection:
    conn = sqlite3.connect(env["exchange_db"])
    conn.row_factory = sqlite3.Row
    return conn


def _insert_order(env, **over) -> int:
    args = {
        "order_type": "SELL",
        "amount": "10",
        "price": "0.001",
        "total": "0.01",
        "remaining": "10",
        "status": "open",
        "user_address": SELLER_AIT,
        "amount_ticks": 1_000_000_000,
        "price_ticks": 10_000,
        "filled_ticks": 0,
        "remaining_ticks": 1_000_000_000,
        "funded_state": "funded",
        "expiry_height": None,
        "backing_tx_hash": LOCK,
        "locked_ticks": 1_000_000_000,
        "seller_eth_address": SELLER_ETH,
    }
    args.update(over)
    conn = _exdb(env)
    cols = ", ".join(args)
    marks = ", ".join("?" for _ in args)
    cur = conn.execute(f"INSERT INTO orders ({cols}) VALUES ({marks})", tuple(args.values()))
    conn.commit()
    oid = cur.lastrowid
    conn.close()
    assert oid is not None
    return oid


def _insert_trade(env, **over) -> int:
    args = {
        "amount": "10",
        "price": "0.001",
        "total": "0.01",
        "buyer_address": BUYER_AIT,
        "seller_address": SELLER_AIT,
        "fee_ait": "0.05",
        "buy_order_id": None,
        "sell_order_id": None,
        "settlement_state": "locked",
    }
    args.update(over)
    conn = _exdb(env)
    cols = ", ".join(args)
    marks = ", ".join("?" for _ in args)
    cur = conn.execute(f"INSERT INTO trades ({cols}) VALUES ({marks})", tuple(args.values()))
    conn.commit()
    tid = cur.lastrowid
    conn.close()
    assert tid is not None
    return tid


def _escrow_address() -> str:
    from eth_keys import keys as eth_keys

    return eth_keys.PrivateKey(bytes.fromhex("22" * 32)).public_key.to_checksum_address()


def _eth_rpc_stub(state: dict[str, Any]):
    """Module-level factory — branches must live outside the fixture
    installer or the complexity ratchet counts them upward."""

    async def _stub(method: str, params: list[Any]) -> Any:
        if method == "eth_getTransactionReceipt":
            return state["receipts"].get(params[0])
        if method == "eth_getTransactionByHash":
            return None
        if method == "eth_blockNumber":
            return hex(500)
        if method == "eth_getTransactionCount":
            return hex(state["nonces"].get(params[1], 0))
        if method == "eth_estimateGas":
            return hex(21_000)
        raise AssertionError(f"unexpected eth_rpc call {method}")

    return _stub


def _escrow_scan_page_stub(state: dict[str, Any]):
    """Page-level scan stub driving the REAL scan machinery (#5019 shape)."""

    async def _transfers_page(address: str, *, limit: int, before_id: int | None = None) -> list[dict]:
        txs = state.setdefault("transfers", [])
        for pos, t in enumerate(txs):
            t.setdefault("transaction_id", pos + 1)
        rows = [t for t in txs if before_id is None or t["transaction_id"] < before_id]
        return sorted(rows, key=lambda t: -t["transaction_id"])[:limit]

    return _transfers_page


def _post_event_stub(state: dict[str, Any]):
    async def _post_event(cfg, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        state["posts"].append(dict(payload))
        override = state["post_responses"].get(payload.get("event"))
        if override is not None:
            return override
        return 200, {"ok": True}

    return _post_event


def _canonical_fetch_stub(state: dict[str, Any]):
    """#2888/#2889 canonical-recheck stub: the chain seals every queried tx
    confirmed at height 1 unless ``state['canonical_txs']`` overrides."""

    async def _fetch_tx(tx_hash: str) -> dict | None:
        canon = state.setdefault("canonical_txs", {})
        if tx_hash in canon:
            return canon[tx_hash]
        return {"tx_hash": tx_hash, "status": "confirmed", "block_height": 1, "block_hash": None}

    return _fetch_tx


async def _pool_proven_free_stub(get: Any, **kwargs: Any) -> tuple[list, None]:
    """Default pool view for harnesses that predate the #5220 probe: proven
    free. Tests exercising the probe script their own seam."""
    return [], None


def _install_stub_state(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """All chain + ETH RPC stubs for ``exchange_env`` — extracted so the
    fixture stays under the complexity ratchet (same pattern as the
    sell-lane harness's ``_install_chain_stubs``)."""

    async def _coro(value):
        return value

    state: dict[str, Any] = {
        "posts": [],
        "post_responses": {},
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

    monkeypatch.setattr(wdm, "_eth_rpc", _eth_rpc_stub(state))

    async def _broadcast(raw: str) -> str:
        state["eth_sends"].append(raw)
        return "0x" + "ee" * 32

    async def _ait_broadcast(tx: dict) -> str:
        state["ait_sends"].append(tx)
        return "0x" + "ff" * 32

    async def _account_view(address: str) -> tuple[int, Decimal]:
        return int(state["escrow_nonce"]), Decimal(str(state["escrow_balance"]))

    async def _no_escrow_below(address: str, before_id: int) -> list[dict]:
        return []

    async def _height() -> int:
        return int(state["chain_height"])

    monkeypatch.setattr(wdm, "_broadcast_release_tx", _broadcast)
    monkeypatch.setattr(sellmon, "_broadcast_ait_tx", _ait_broadcast)
    monkeypatch.setattr(sellmon, "_account_view", _account_view)
    monkeypatch.setattr(sellmon, "_fetch_transfers_page", _escrow_scan_page_stub(state))
    # #5220 seam architecture: the pool probe beside the sealed scan,
    # proven-free by default — these pins exercise the sealed-list paths.
    monkeypatch.setattr(esd, "pending_mempool_txs", _pool_proven_free_stub, raising=False)
    monkeypatch.setattr(sellmon, "_fetch_escrow_below", _no_escrow_below)
    monkeypatch.setattr(sellmon, "_fetch_tx_by_hash", _canonical_fetch_stub(state))
    monkeypatch.setattr(sellmon, "_chain_height", _height)
    monkeypatch.setattr(esm, "_post_event", _post_event_stub(state))
    monkeypatch.setattr(esm, "_db_initialized", False)
    monkeypatch.setattr(esm, "_exchange_polling_enabled", True)
    esd._inbound_absent_counts.clear()
    return state


@pytest.fixture
def exchange_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Mirror of the exchange-monitor harness environment — same key slot,
    same env surface, same stubs (kept deliberately in lockstep with
    test_exchange_settlement_monitor.exchange_env)."""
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
    monkeypatch.delenv("EXCHANGE_SETTLEMENT_MAX_ETH_PER_TX", raising=False)
    monkeypatch.delenv("ETH_WITHDRAW_MIN_RESERVE", raising=False)
    monkeypatch.delenv("BRIDGE_MAX_PAYOUT_FRACTION", raising=False)

    monkeypatch.setattr(wdm, "BRIDGE_ENABLED", True)
    monkeypatch.setattr(wdm, "ETH_WALLET_ADDRESS", TEST_ETH_ADDRESS)
    monkeypatch.setattr(wdm, "ETH_WALLET_PRIVATE_KEY", TEST_ETH_PRIVATE_KEY)
    monkeypatch.setattr(wdm, "BRIDGE_ADMIN_PRIVATE_KEY", "")
    monkeypatch.setattr(wdm, "ETH_WITHDRAW_GAS", "")
    monkeypatch.setattr(wdm, "BLOCKCHAIN_RPC_URL", "http://localhost:0")

    state = _install_stub_state(monkeypatch)

    with patch("wallet_app.bridge.bridge_db.DB_PATH", str(bridge_db_path)):
        init_db()
        from apps.exchange.simple_exchange import db as exchange_db_mod

        exchange_db_mod.init_db()
        state["escrow"] = escrow
        state["exchange_db"] = str(exchange_db_path)
        yield state


def _sealed_outflow(
    env,
    *,
    to: str,
    ait: Decimal,
    nonce: int,
    tx_hash: str,
    exs_lock: str | None = None,
    exs_ref: str | None = None,
    height: int = 950,
    sender: str | None = None,
) -> dict[str, Any]:
    """A sealed escrow outbound TRANSFER as the chain scan returns it."""
    payload: dict[str, Any] = {"reason": "x"}
    if exs_lock is not None:
        payload["exs_lock"] = exs_lock
    if exs_ref is not None:
        payload["exs_ref"] = exs_ref
    return {
        "tx_hash": tx_hash,
        "sender": sender or env["escrow"],
        "recipient": to,
        "value": ait_to_units(ait),
        "payload": payload,
        "block_height": height,
        "nonce": nonce,
        "status": "confirmed",
    }


def _order_refund_row(env, *, lock: str = LOCK, amount: Decimal = Decimal("10")) -> dict[str, Any]:
    """An order_refund row in refund_pending — the exact pre-sweep position
    of the audit's restored orphan-refund row."""
    sid = insert_exchange_settlement(
        "order_refund",
        -9501,
        seller_address=SELLER_AIT,
        amount_ait=amount,
        lock_tx_hash=lock,
    )
    assert sid
    update_exchange_settlement(sid, "refund_pending", expected_statuses={"locked"})
    row = get_exchange_settlement("order_refund", -9501)
    assert row is not None
    return row


def _trade_settle_row(env, ref_id: int, *, lock: str = LOCK, status: str = "settling", **upd) -> dict[str, Any]:
    """A trade settlement row with the lock anchor — settle-leg pins.
    ref_id must be the exchange.db trade id (the mirror alignment)."""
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
    if status != "locked" or upd:
        update_exchange_settlement(sid, status, expected_statuses={"locked"}, **upd)
    row = get_exchange_settlement("trade", ref_id)
    assert row is not None
    return row


def _linked_open_trade(env) -> int:
    """The case-4 shape in exchange.db: a real open trade with both order
    links (the trade is still open post-restore)."""
    sell_oid = _insert_order(env)
    buy_oid = _insert_order(env, order_type="BUY", user_address=BUYER_AIT)
    return _insert_trade(env, buy_order_id=buy_oid, sell_order_id=sell_oid, settlement_state="settling")


# --- case 5: the orphan-refund lane --------------------------------------


@pytest.mark.asyncio
async def test_p1_settled_lock_orphan_refund_held_not_paid(exchange_env):
    """The case-5 defect verbatim: the lock was SETTLED pre-restore — both
    settle legs sealed carrying this lock's exs_lock. The orphan-refund
    path must never sweep — the row holds for operator reconciliation."""
    _order_refund_row(exchange_env)
    exchange_env["transfers"] = [
        _sealed_outflow(exchange_env, to=BUYER_AIT, ait=Decimal("10"), nonce=0, tx_hash="0xleg1", exs_lock=LOCK),
        _sealed_outflow(exchange_env, to=TEST_TREASURY, ait=Decimal("0.05"), nonce=1, tx_hash="0xleg2", exs_lock=LOCK),
    ]
    await esm.poll_exchange_settlements_once()
    assert exchange_env["ait_sends"] == [], (
        f"DOUBLE PAYMENT — orphan refund broadcast although the lock was settled on chain: {exchange_env['ait_sends']}"
    )
    row = get_exchange_settlement("order_refund", -9501)
    assert row["status"] == "needs_review_sweep", f"a settled-then-orphaned lock must hold, got {row['status']}"


@pytest.mark.asyncio
async def test_p2_refunded_lock_adopted_not_repaid(exchange_env):
    """Already refunded pre-restore: the sealed outflow to the SELLER is
    this row's own refund — adopt it, never broadcast a second."""
    _order_refund_row(exchange_env)
    exchange_env["transfers"] = [
        _sealed_outflow(exchange_env, to=SELLER_AIT, ait=Decimal("10"), nonce=0, tx_hash="0xrefd", exs_lock=LOCK)
    ]
    await esm.poll_exchange_settlements_once()
    assert exchange_env["ait_sends"] == [], "second refund broadcast although the refund is sealed on chain"
    row = get_exchange_settlement("order_refund", -9501)
    assert row["status"] == "refunded", f"the row should adopt chain truth as refunded, got {row['status']}"
    assert row["refund_tx_hash"] == "0xrefd"


@pytest.mark.asyncio
async def test_p3_clean_chain_orphan_refund_proceeds(exchange_env):
    """Both-ways control: a genuinely unprocessed orphan lock is refunded
    exactly once, exactly as before."""
    _order_refund_row(exchange_env)
    exchange_env["transfers"] = []
    await esm.poll_exchange_settlements_once()
    assert len(exchange_env["ait_sends"]) == 1, "a genuine orphan must still be refunded"
    assert exchange_env["ait_sends"][0]["to"].lower() == SELLER_AIT.lower()


@pytest.mark.asyncio
async def test_p4_scan_failure_fails_closed(exchange_env, monkeypatch):
    """The scan cannot prove absence — never sign."""
    _order_refund_row(exchange_env)

    async def _boom(address):
        raise RuntimeError("node unreachable")

    monkeypatch.setattr(sellmon, "_fetch_transfers_scan", _boom)
    exchange_env["transfers"] = []
    await esm.poll_exchange_settlements_once()
    assert exchange_env["ait_sends"] == [], "signed a sweep with the scan inconclusive — fail-open"
    row = get_exchange_settlement("order_refund", -9501)
    assert row["status"] != "refunded"


@pytest.mark.asyncio
async def test_p5_unsealed_outflow_defers(exchange_env):
    """A reference-carrying outflow with no block_height may still seal —
    the scan is inconclusive and the sweep defers."""
    _order_refund_row(exchange_env)
    unsealed = _sealed_outflow(exchange_env, to=SELLER_AIT, ait=Decimal("10"), nonce=0, tx_hash="0xpend", exs_lock=LOCK)
    unsealed["block_height"] = None
    exchange_env["transfers"] = [unsealed]
    await esm.poll_exchange_settlements_once()
    assert exchange_env["ait_sends"] == [], "signed although a reference-carrying outflow is in flight"
    row = get_exchange_settlement("order_refund", -9501)
    assert row["status"] != "refunded"


@pytest.mark.asyncio
async def test_p6_legacy_exs_ref_evidence_holds_never_adopts(exchange_env):
    """Pre-fix envelopes carry only exs_ref — the row id. A fresh
    post-restore row can collide with a lost row's id, so legacy evidence
    is HOLD-ONLY even when it matches the refund shape exactly."""
    row = _order_refund_row(exchange_env)
    exchange_env["transfers"] = [
        _sealed_outflow(exchange_env, to=SELLER_AIT, ait=Decimal("10"), nonce=0, tx_hash="0xleg", exs_ref=str(row["id"]))
    ]
    await esm.poll_exchange_settlements_once()
    assert exchange_env["ait_sends"] == []
    fresh = get_exchange_settlement("order_refund", -9501)
    assert fresh["status"] == "needs_review_sweep", f"legacy row-id evidence must hold, never adopt — got {fresh['status']}"


@pytest.mark.asyncio
async def test_p9_foreign_reference_carrier_never_counts(exchange_env):
    """A reference-carrying tx from a stranger's account is not this
    escrow's outflow — the refund proceeds."""
    _order_refund_row(exchange_env)
    exchange_env["transfers"] = [
        _sealed_outflow(
            exchange_env,
            to=SELLER_AIT,
            ait=Decimal("10"),
            nonce=0,
            tx_hash="0xfrgn",
            exs_lock=LOCK,
            sender="0x9999999999999999999999999999999999999999",
        )
    ]
    await esm.poll_exchange_settlements_once()
    assert len(exchange_env["ait_sends"]) == 1, "foreign reference noise must not block a genuine refund"


# --- case 4 (AIT half): the settle-leg lane -------------------------------


@pytest.mark.asyncio
async def test_p7_settle_leg1_sealed_adopted_not_resent(exchange_env):
    """Case 4, buyer-amount half: the row re-enters settling intent-less
    post-restore but leg 1 (amount→buyer) is sealed carrying exs_lock —
    adopt the leg, never re-sign it."""
    tid = _linked_open_trade(exchange_env)
    eth_hash = "0x" + "ee" * 32
    _trade_settle_row(exchange_env, tid, status="released", eth_tx_hash=eth_hash, release_nonce=3)
    exchange_env["receipts"][eth_hash] = {"status": "0x1", "blockNumber": "0x100"}
    exchange_env["transfers"] = [
        _sealed_outflow(exchange_env, to=BUYER_AIT, ait=Decimal("10"), nonce=0, tx_hash="0xl1", exs_lock=LOCK)
    ]
    await esm.poll_exchange_settlements_once()
    sends = exchange_env["ait_sends"]
    assert not [s for s in sends if s["to"].lower() == BUYER_AIT.lower()], "buyer amount re-signed although leg 1 is sealed"
    row = get_exchange_settlement("trade", tid)
    assert row["settle_ait_tx_hash"] == "0xl1", f"leg 1 should be adopted from chain, got {row['settle_ait_tx_hash']}"


@pytest.mark.asyncio
async def test_p8_inline_leg2_never_resigns_sealed_fee(exchange_env):
    """The inline-sign danger shape: the backup carries leg 1's intent while
    the chain already sealed BOTH legs. Pre-fix the resolver nonce-matched
    leg 1 and inline-signed leg 2 a second time — fee paid twice."""
    blob = json.dumps(
        {
            "to": BUYER_AIT,
            "nonce": 0,
            "payload": {"exs_ref": "x", "reason": "settling"},
            "signature": "ab" * 65,
        }
    )
    tid = _linked_open_trade(exchange_env)
    row0 = _trade_settle_row(exchange_env, tid, escrow_out_nonce=0, escrow_out_tx=blob)
    exchange_env["escrow_nonce"] = 2  # both nonces consumed
    exchange_env["transfers"] = [
        _sealed_outflow(
            exchange_env, to=BUYER_AIT, ait=Decimal("10"), nonce=0, tx_hash="0xl1", exs_lock=LOCK, exs_ref=str(row0["id"])
        ),
        _sealed_outflow(
            exchange_env,
            to=TEST_TREASURY,
            ait=Decimal("0.05"),
            nonce=1,
            tx_hash="0xl2",
            exs_lock=LOCK,
            exs_ref=str(row0["id"]),
        ),
    ]
    await esm.poll_exchange_settlements_once()
    sends = exchange_env["ait_sends"]
    assert not [s for s in sends if s["to"].lower() == TEST_TREASURY.lower()], (
        f"DOUBLE PAYMENT — fee leg re-signed although sealed on chain: {sends}"
    )
    row = get_exchange_settlement("trade", tid)
    assert row["status"] == "settled", f"both legs sealed — the row should reach settled, got {row['status']}"
