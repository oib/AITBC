"""#5220 AUDIT-WALLET-EXCHANGE-NONCE-AFTER-SCAN-1 — an exchange payment waiting
in the pool is invisible to the sealed scan, and the stepped nonce pays twice.

After a restore, the exchange refund to the seller or the settlement leg-1
payment to the buyer can go out twice: ``_prior_outflow_gate_exchange`` scans
the sealed transfer list, proves a false absence while the first payment
waits in the mempool, and the nonce read behind the scan steps over the
waiting envelope's nonce — both seal.

The auditor's direction, pinned here (the #5218 shape applied to the
exchange lane):

* the gate must read the pool FIRST and the sealed list SECOND — the reverse
  order still pays twice when the payment leaves the pool and seals inside
  the check (neither read sees it);
* a reference-matching escrow transfer waiting in the pool puts the row off;
* an unreadable pool also puts it off — never prove absence on a probe miss;
* exact ``exs_lock`` matches and legacy ``exs_ref`` matches both count —
  deferring is always safe and only the escrow's own envelopes match.

Pins:

* P1  refund lane: waiting in the pool → nothing signed (the defect verbatim)
* P2  settle leg 1: waiting in the pool → nothing signed (the defect verbatim)
* P3  ordering proof: seals inside the check — pool-first ordering blocks,
      scan-first misses it in both reads
* P4  unreadable pool → put off, nothing signed
* P5  legacy exs_ref-only pooled envelope → also puts the row off
* P6  control: nothing anywhere → the refund lands exactly once
* P7  control: a pooled foreign reference does not block
* P8  control: a pooled reference-carrier from a foreign sender does not
      block — crafted dust must never freeze the lane
* P9  control: the #5092 sealed adoption is intact with the probe in place
"""

from __future__ import annotations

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
    """Page-level scan stub driving the REAL scan machinery. In race mode the
    first read happens while the payment is still pooled — it is invisible to
    the sealed list — and flips the world behind it: the payment has now
    sealed and left the pool, so a pool probe made only after this read
    misses it too. Pool-first ordering is the only order that cannot lose it."""

    async def _transfers_page(address: str, *, limit: int, before_id: int | None = None) -> list[dict]:
        """Every read answers truthfully as-of its position: before the seal
        the payment is not in the sealed list; after it, it is. ``seal_after``
        counts read events (scans and pool probes share one clock) — the
        auditor's k-matrix: the payment seals after the k-th read."""
        state["read_count"] = state.get("read_count", 0) + 1
        seal_after = state.get("seal_after")
        sealed = seal_after is not None and state["read_count"] > seal_after
        state["call_order"].append("scan")
        txs = list(state.setdefault("transfers", []))
        if sealed:
            for pooled in state.get("pool_rows", []):
                row = dict(pooled)
                row["block_height"] = 960
                row["status"] = "confirmed"
                txs.append(row)
        for pos, tx in enumerate(txs):
            tx.setdefault("transaction_id", pos + 1)
        rows = [tx for tx in txs if before_id is None or tx["transaction_id"] < before_id]
        return sorted(rows, key=lambda tx: -tx.get("transaction_id", 0))[:limit]

    return _transfers_page


def _mempool_probe_stub(state: dict[str, Any]):
    """The ``pending_mempool_txs`` seam: scripts the pool view. In race mode
    a probe made after the seal flip sees an empty pool — the payment has
    left it — exactly the interleaving the ordering proof needs."""

    async def _probe(get: Any, **kwargs: Any):
        state["read_count"] = state.get("read_count", 0) + 1
        state["call_order"].append("probe")
        if state.get("pool_error") is not None:
            return None, state["pool_error"]
        seal_after = state.get("seal_after")
        sealed = seal_after is not None and state["read_count"] > seal_after
        if sealed:
            return [], None  # the payment has left the pool
        return list(state.get("pool_rows", [])), None

    return _probe


def _post_event_stub(state: dict[str, Any]):
    async def _post_event(cfg, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        state["posts"].append(dict(payload))
        override = state["post_responses"].get(payload.get("event"))
        if override is not None:
            return override
        return 200, {"ok": True}

    return _post_event


def _canonical_fetch_stub(state: dict[str, Any]):
    async def _fetch_tx(tx_hash: str) -> dict | None:
        canon = state.setdefault("canonical_txs", {})
        if tx_hash in canon:
            return canon[tx_hash]
        return {"tx_hash": tx_hash, "status": "confirmed", "block_height": 1, "block_hash": None}

    return _fetch_tx


def _install_stub_state(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    async def _coro(value):
        return value

    state: dict[str, Any] = {
        "posts": [],
        "post_responses": {},
        "eth_sends": [],
        "ait_sends": [],
        "transfers": [],
        "pool_rows": [],
        "pool_error": None,
        "seal_after": None,
        "read_count": 0,
        "call_order": [],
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
    monkeypatch.setattr(sellmon, "_fetch_escrow_below", _no_escrow_below)
    monkeypatch.setattr(sellmon, "_fetch_tx_by_hash", _canonical_fetch_stub(state))
    monkeypatch.setattr(sellmon, "_chain_height", _height)
    monkeypatch.setattr(esm, "_post_event", _post_event_stub(state))
    monkeypatch.setattr(esm, "_db_initialized", False)
    monkeypatch.setattr(esm, "_exchange_polling_enabled", True)
    # the #5220 seam: the exchange gate's mempool probe
    # raising=False: unfixed code carries no such seam — the pins must RUN
    # against it and fail with the defect shape (the double payment), not
    # error at setup. Post-fix the seam exists and the stub binds.
    monkeypatch.setattr(esd, "pending_mempool_txs", _mempool_probe_stub(state), raising=False)
    esd._inbound_absent_counts.clear()
    return state


@pytest.fixture
def exchange_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Mirror of the test_restore_exchange_sweep_5092 harness — same key slot,
    same env surface, same stubs, plus the pool-probe seam."""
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


def _pooled_outflow(
    env,
    *,
    to: str,
    ait: Decimal,
    nonce: int,
    tx_hash: str,
    exs_lock: str | None = None,
    exs_ref: str | None = None,
    sender: str | None = None,
) -> dict[str, Any]:
    """The mempool shape of an escrow outflow — no block_height, no seal."""
    payload: dict[str, Any] = {"reason": "x"}
    if exs_lock is not None:
        payload["exs_lock"] = exs_lock
    if exs_ref is not None:
        payload["exs_ref"] = exs_ref
    return {
        "tx_hash": tx_hash,
        "sender": sender or env["escrow"],
        "from": sender or env["escrow"],
        "recipient": to,
        "to": to,
        "value": ait_to_units(ait),
        "payload": payload,
        "nonce": nonce,
        "type": "TRANSFER",
    }


def _order_refund_row(env, *, lock: str = LOCK, amount: Decimal = Decimal("10")) -> dict[str, Any]:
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
    sell_oid = _insert_order(env)
    buy_oid = _insert_order(env, order_type="BUY", user_address=BUYER_AIT)
    return _insert_trade(env, buy_order_id=buy_oid, sell_order_id=sell_oid, settlement_state="settling")


# --- the defect, both lanes -----------------------------------------------


@pytest.mark.asyncio
async def test_p1_refund_waiting_in_pool_blocks_the_second_payment(exchange_env):
    """The defect verbatim, refund lane: the first refund waits in the pool
    carrying this lock's exs_lock — nothing may be signed."""
    _order_refund_row(exchange_env)
    exchange_env["pool_rows"] = [
        _pooled_outflow(exchange_env, to=SELLER_AIT, ait=Decimal("10"), nonce=0, tx_hash="0xpool1", exs_lock=LOCK)
    ]
    await esm.poll_exchange_settlements_once()
    assert exchange_env["ait_sends"] == [], (
        f"DOUBLE PAYMENT — refund signed although the first refund waits in the pool: {exchange_env['ait_sends']}"
    )
    row = get_exchange_settlement("order_refund", -9501)
    assert row["status"] == "refund_pending", f"a put-off row keeps its state for the next pass, got {row['status']}"


@pytest.mark.asyncio
async def test_p2_settle_leg1_waiting_in_pool_blocks_the_second_payment(exchange_env):
    """The defect verbatim, settlement leg 1: the buyer-amount payment waits
    in the pool — the sweep must not sign a second."""
    tid = _linked_open_trade(exchange_env)
    eth_hash = "0x" + "ee" * 32
    _trade_settle_row(exchange_env, tid, status="released", eth_tx_hash=eth_hash, release_nonce=3)
    exchange_env["receipts"][eth_hash] = {"status": "0x1", "blockNumber": "0x100"}
    exchange_env["pool_rows"] = [
        _pooled_outflow(exchange_env, to=BUYER_AIT, ait=Decimal("10"), nonce=0, tx_hash="0xpool2", exs_lock=LOCK)
    ]
    await esm.poll_exchange_settlements_once()
    sends = exchange_env["ait_sends"]
    assert not [s for s in sends if s["to"].lower() == BUYER_AIT.lower()], (
        f"DOUBLE PAYMENT — leg 1 re-signed although the buyer payment waits in the pool: {sends}"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("seal_after", [1, 2, 3, 4, 5, 6, 7, 8])
async def test_p3_seals_inside_the_check_never_double_pays(exchange_env, seal_after):
    """The auditor's k-matrix: the waiting payment seals after the k-th read
    of the node. Whatever the interleaving, the sweep must never sign a
    second envelope — pool-first ordering is what makes every k safe: the
    probe catches it while pooled, the sealed scan behind catches it once
    sealed, and exactly one of the two reads always sees it."""
    _order_refund_row(exchange_env)
    exchange_env["seal_after"] = seal_after
    exchange_env["pool_rows"] = [
        _pooled_outflow(exchange_env, to=SELLER_AIT, ait=Decimal("10"), nonce=0, tx_hash="0xpool3", exs_lock=LOCK)
    ]
    await esm.poll_exchange_settlements_once()
    assert exchange_env["ait_sends"] == [], (
        f"DOUBLE PAYMENT with the seal after read {seal_after} — "
        f"call_order={exchange_env['call_order']}: {exchange_env['ait_sends']}"
    )


@pytest.mark.asyncio
async def test_p4_unreadable_pool_puts_off(exchange_env):
    """A probe miss never proves absence — the pool could be hiding the first payment."""
    _order_refund_row(exchange_env)
    exchange_env["pool_error"] = RuntimeError("node unreachable")
    await esm.poll_exchange_settlements_once()
    assert exchange_env["ait_sends"] == [], "signed with the pool unreadable — fail-open"
    row = get_exchange_settlement("order_refund", -9501)
    assert row["status"] == "refund_pending"


@pytest.mark.asyncio
async def test_p5_legacy_exs_ref_pooled_envelope_also_defers(exchange_env):
    """A pooled envelope carrying only the legacy exs_ref (pre-#5092 shape)
    is still this lane's own payment in flight — deferring is always safe
    and the sender constraint means no stranger can freeze the lane."""
    row = _order_refund_row(exchange_env)
    exchange_env["pool_rows"] = [
        _pooled_outflow(exchange_env, to=SELLER_AIT, ait=Decimal("10"), nonce=0, tx_hash="0xpool5", exs_ref=str(row["id"]))
    ]
    await esm.poll_exchange_settlements_once()
    assert exchange_env["ait_sends"] == [], "signed although a legacy-reference payment waits in the pool"
    fresh = get_exchange_settlement("order_refund", -9501)
    assert fresh["status"] == "refund_pending"


# --- controls ---------------------------------------------------------------


@pytest.mark.asyncio
async def test_p6_clean_chain_refunds_exactly_once(exchange_env):
    """Both-ways control: genuinely unprocessed — the refund still lands once."""
    _order_refund_row(exchange_env)
    await esm.poll_exchange_settlements_once()
    assert len(exchange_env["ait_sends"]) == 1, "a genuine orphan must still be refunded"
    assert exchange_env["ait_sends"][0]["to"].lower() == SELLER_AIT.lower()


@pytest.mark.asyncio
async def test_p7_foreign_reference_in_pool_does_not_block(exchange_env):
    """A pooled escrow transfer referencing ANOTHER lock is not this row's payment."""
    _order_refund_row(exchange_env)
    exchange_env["pool_rows"] = [
        _pooled_outflow(exchange_env, to=BUYER_AIT, ait=Decimal("3"), nonce=0, tx_hash="0xpool7", exs_lock="0x" + "ab" * 32)
    ]
    await esm.poll_exchange_settlements_once()
    assert len(exchange_env["ait_sends"]) == 1, "an unrelated pooled transfer must not freeze the lane"


@pytest.mark.asyncio
async def test_p8_foreign_sender_reference_in_pool_does_not_block(exchange_env):
    """A crafted reference-carrier from another sender must never freeze
    sweeps — only the escrow account's own envelopes count."""
    _order_refund_row(exchange_env)
    exchange_env["pool_rows"] = [
        _pooled_outflow(
            exchange_env,
            to=SELLER_AIT,
            ait=Decimal("10"),
            nonce=0,
            tx_hash="0xpool8",
            exs_lock=LOCK,
            sender="0x9999999999999999999999999999999999999999",
        )
    ]
    await esm.poll_exchange_settlements_once()
    assert len(exchange_env["ait_sends"]) == 1, "a foreign crafted reference must not suppress the real refund"


@pytest.mark.asyncio
async def test_p9_sealed_refund_still_adopted(exchange_env):
    """Control: the #5092 adoption is intact with the probe in place — a
    sealed refund on chain is adopted, nothing signed, pool proven free."""
    _order_refund_row(exchange_env)
    exchange_env["transfers"] = [
        _sealed_outflow(exchange_env, to=SELLER_AIT, ait=Decimal("10"), nonce=0, tx_hash="0xrefd", exs_lock=LOCK)
    ]
    await esm.poll_exchange_settlements_once()
    assert exchange_env["ait_sends"] == [], "second refund broadcast although the refund is sealed on chain"
    row = get_exchange_settlement("order_refund", -9501)
    assert row["status"] == "refunded", f"the row should adopt chain truth as refunded, got {row['status']}"
    assert row["refund_tx_hash"] == "0xrefd"
