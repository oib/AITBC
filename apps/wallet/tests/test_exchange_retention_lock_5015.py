"""#5015 — AUDIT-EXCHANGE-RETENTION-LOCK-REMAINDER-1 pins.

`purge_terminal_records` deleted closed orders 30 days after creation and
settled trades 90 days after creation — while the wallet bridge still
needs both: the stranded-lock refund scan computes the remainder as
lock − Σ(trade draws) from those rows, and `_ensure_trade_rows` takes
the lock hash from the sell order. The auditor reproduced three losses:

1. refund too large — a 90-day-old trade purges out from under a
   still-open order; the cancel-time refund then misses the draw and
   pays the full lock (the difference comes out of the shared escrow,
   which holds other users' locks);
2. refund never made — a closed order purges while a trade is still
   live; when the trade settles no refund row ever appears;
3. trade cannot settle — the filled order purges while a trade waits
   for the seller's payout address; the settlement row then lacks the
   lock hash and parks.

The fix: a SELL order is kept until its lock is fully accounted for —
the scan writes the resolution back (`order_lock_resolved` event,
`orders.lock_resolved_at`) before marking the order terminal — and
trades are kept as long as their sell order exists.

Harness: real scan (`_refund_stranded_locks`), real `_ensure_trade_rows`,
real `purge_terminal_records`, real exchange/bridge schemas. Chain,
broadcast and HTTP seams are stubbed; `order_lock_resolved` posts route
into the REAL endpoint handler against the same exchange.db so the
write-back round-trips for real.
"""

import json
import os
import sqlite3
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

import wallet_app.bridge.exchange_settlement_driver as esd
import wallet_app.bridge.exchange_settlement_monitor as esm
import wallet_app.bridge.bridge_withdraw_monitor as wdm
from aitbc.security.encryption import encrypt_value
from wallet_app.bridge.bridge_db import (
    get_exchange_settlement,
    init_db,
    insert_monitor_mark,
    monitor_mark,
)

TEST_ESCROW_KEY = "0x" + "22" * 32
SELLER_AIT = "0x70997970C51812dc3A010C7d01b50e0d17dc79C8"
BUYER_AIT = "0x3C44CdDdB6a900fa2b585dd299e03d12FA4293BC"
SELLER_ETH = "0x90F79bf6EB2c4f870365E785982E1f101E93b906"
TEST_TREASURY = "0x15d34AAf54267DB7D7c367839AAf71A00a2C6A65"
TEST_ETH_ADDRESS = "0xf39Fd6e51aad88F6F4ce6aB8827279cffFb92266"
TEST_ETH_PRIVATE_KEY = "0xac0974bec39a17e36ba4a6b4d238ff944bacb478cbed5efcae784d7bf4f2ff80"
LOCK = "0x" + "ab" * 32
_ESCROW_PASSWORD = "test-escrow-password"

_TICKS_PER_UNIT = 100_000_000


def _ticks(ait: str) -> int:
    return int(Decimal(ait) * _TICKS_PER_UNIT)


def _days_ago(days: int) -> str:
    return (datetime.now(UTC) - timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")


def _canonical_fetch_stub(state: dict[str, Any]):
    """The lock-probe seam: canonical_txs maps hash -> tx view (or None)."""

    async def _fetch_tx(tx_hash: str) -> dict | None:
        canon = state.get("canonical_txs", {})
        if tx_hash in canon:
            return canon[tx_hash]
        return {"tx_hash": tx_hash, "status": "confirmed", "block_height": 1, "block_hash": None}

    return _fetch_tx


def _stub_chain_seams(monkeypatch: pytest.MonkeyPatch, state: dict[str, Any]) -> None:
    """Broadcast/account/scan/height seams driven by ``state`` — module level
    so the fixture body stays linear setup (c901)."""
    import wallet_app.bridge.sell_escrow_monitor as sellmon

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

    async def _lock_sender(cfg, tx_hash: str) -> str | None:
        return state.get("lock_senders", {}).get(tx_hash)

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
    monkeypatch.setattr(esm, "_lock_sender", _lock_sender)


def _route_post_event(state: dict[str, Any], exchange_db_path: str):
    """The internal-endpoint seam. ``order_lock_resolved`` routes into the
    REAL exchange event handler against the same exchange.db — the
    write-back round-trips for real. Everything else records + 200.
    ``state['post_fail_events']`` optionally forces a 503 for named events
    (transient-refusal pins)."""

    async def _post_event(cfg: esm.ExchangeCfg, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        event = str(payload.get("event"))
        state["posts"].append(dict(payload))
        if event in state.get("post_fail_events", set()):
            return 503, {"error": "forced transient refusal"}
        if event == "order_lock_resolved":
            return _drive_real_lock_resolved(exchange_db_path, payload)
        return 200, {"ok": True}

    return _post_event


def _drive_real_lock_resolved(exchange_db_path: str, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    """Invoke the real ``_event_order_lock_resolved`` handler logic against
    the real exchange db — the same binding style the exchange test suite
    uses. Tolerant of the pre-fix tree, where the event does not exist:
    then the real dispatcher would answer 400 Unknown settlement event."""
    from apps.exchange.simple_exchange.handlers.exchange import ExchangeMixin

    handler_fn = getattr(ExchangeMixin, "_event_order_lock_resolved", None)
    if handler_fn is None:
        return 400, {"error": "Unknown settlement event"}
    captured: dict[str, Any] = {"status": 200, "body": {}}

    h = MagicMock(spec=ExchangeMixin)

    def _send_json_response(body, status=200):
        captured["status"] = status
        captured["body"] = body

    def _send_error(status, message):
        captured["status"] = status
        captured["body"] = {"error": message}

    h.send_json_response = _send_json_response
    h.send_error = _send_error
    h._internal_txn = lambda work: ExchangeMixin._internal_txn(h, work)
    # the real _internal_txn calls self.send_json_response — h already wired
    handler_fn(h, payload)
    return int(captured["status"]), dict(captured["body"] or {})


def _escrow_address() -> str:
    from eth_keys import keys as eth_keys

    return eth_keys.PrivateKey(bytes.fromhex("22" * 32)).public_key.to_checksum_address()


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """5015 harness: throwaway bridge+exchange DBs with the real schemas,
    the real purge function, the real scan; chain/HTTP seams stubbed."""
    import wallet_app.bridge.sell_escrow_monitor as sellmon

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
        "canonical_txs": {},
        "lock_senders": {},
        "post_fail_events": set(),
    }
    _stub_chain_seams(monkeypatch, state)
    monkeypatch.setattr(esm, "_post_event", _route_post_event(state, str(exchange_db_path)))
    monkeypatch.setattr(esm, "_db_initialized", False)
    monkeypatch.setattr(esm, "_exchange_polling_enabled", True)

    with patch("wallet_app.bridge.bridge_db.DB_PATH", str(bridge_db_path)):
        init_db()
        from apps.exchange.simple_exchange import db as exchange_db_mod

        exchange_db_mod.init_db()
        state["escrow"] = escrow
        state["exchange_db"] = str(exchange_db_path)
        yield state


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
        "locked_ticks": _ticks("100"),
        "seller_eth_address": None,
        "created_at": datetime.now(UTC).strftime("%Y-%m-%d %H:%M:%S"),
    }
    args.update(over)
    conn = _exdb(env)
    cols = ", ".join(args)
    marks = ", ".join("?" for _ in args)
    cur = conn.execute(f"INSERT INTO orders ({cols}) VALUES ({marks})", tuple(args.values()))  # nosec # test-only fixed columns
    conn.commit()
    oid = cur.lastrowid
    conn.close()
    assert oid is not None
    return oid


def _insert_trade(env, **over) -> int:
    args = {
        "amount": "39.95",
        "price": "0.001",
        "total": "0.04",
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
    cur = conn.execute(f"INSERT INTO trades ({cols}) VALUES ({marks})", tuple(args.values()))  # nosec # test-only fixed columns
    conn.commit()
    tid = cur.lastrowid
    conn.close()
    assert tid is not None
    return tid


def _set_created(env, table: str, row_id: int, days: int) -> None:
    conn = _exdb(env)
    conn.execute(f"UPDATE {table} SET created_at = ? WHERE id = ?", (_days_ago(days), row_id))  # nosec # fixed literals
    conn.commit()
    conn.close()


def _purge(env) -> dict[str, int]:
    from apps.exchange.simple_exchange.db import purge_terminal_records

    return purge_terminal_records(order_retention_days=30, trade_retention_days=90)


def _order_row(env, oid: int) -> sqlite3.Row | None:
    conn = _exdb(env)
    row = conn.execute("SELECT * FROM orders WHERE id = ?", (oid,)).fetchone()
    conn.close()
    return row


def _trade_row(env, tid: int) -> sqlite3.Row | None:
    conn = _exdb(env)
    row = conn.execute("SELECT * FROM trades WHERE id = ?", (tid,)).fetchone()
    conn.close()
    return row


def _cfg(env) -> esm.ExchangeCfg:
    return esm._exchange_config()


# ---------------------------------------------------------------------------
# Case 1 — refund too large (seller-exploitable)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p1_old_trade_survives_while_order_open_so_refund_is_net(env):
    """Case 1 verbatim: order open 95 days, trade settled 94 days ago. The
    purge runs; then the order is cancelled. The refund must be the lock
    minus the draw (60 of 100) — never the full lock."""
    oid = _insert_order(env, status="open")
    _set_created(env, "orders", oid, 95)
    tid = _insert_trade(env, sell_order_id=oid, settlement_state="settled")
    _set_created(env, "trades", tid, 94)

    _purge(env)
    assert _trade_row(env, tid) is not None, "the trade must survive while its order exists"

    conn = _exdb(env)
    conn.execute("UPDATE orders SET status = 'cancelled' WHERE id = ?", (oid,))
    conn.commit()
    conn.close()

    stats = {"refunds": 0}
    await esm._refund_stranded_locks(_cfg(env), stats)
    refund = get_exchange_settlement("order_refund", oid)
    assert refund is not None, "the cancel-time refund row must exist"
    assert Decimal(str(refund["amount_ait"])) == Decimal("60"), (
        f"refund must be net of the draw: 60 AIT, got {refund['amount_ait']}"
    )


# ---------------------------------------------------------------------------
# Case 2 — refund never made
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p2_closed_order_with_live_trade_survives_purge_and_refunds(env):
    """Case 2 verbatim: order cancelled 40 days ago, one trade still live.
    The purge runs; the trade settles; the scan must create the 60 AIT
    remainder refund."""
    oid = _insert_order(env, status="cancelled")
    _set_created(env, "orders", oid, 40)
    tid = _insert_trade(env, sell_order_id=oid, settlement_state="locked")

    _purge(env)
    assert _order_row(env, oid) is not None, "an order whose lock is unaccounted must survive the purge"

    conn = _exdb(env)
    conn.execute("UPDATE trades SET settlement_state = 'settled' WHERE id = ?", (tid,))
    conn.commit()
    conn.close()

    stats = {"refunds": 0}
    await esm._refund_stranded_locks(_cfg(env), stats)
    refund = get_exchange_settlement("order_refund", oid)
    assert refund is not None, "once the last trade settles the remainder refund must be created"
    assert Decimal(str(refund["amount_ait"])) == Decimal("60")


# ---------------------------------------------------------------------------
# Case 3 — trade cannot settle
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p3_filled_order_survives_until_trade_row_carries_lock(env):
    """Case 3 verbatim: a trade waits for the seller's payout address while
    its filled order passes 30 days. After the purge + address registration,
    `_ensure_trade_rows` must build the settlement row WITH the lock hash."""
    oid = _insert_order(env, status="filled", seller_eth_address=None)
    _set_created(env, "orders", oid, 35)
    buy_oid = _insert_order(
        env,
        order_type="BUY",
        status="filled",
        backing_tx_hash=None,
        locked_ticks=None,
        user_address=BUYER_AIT,
    )
    tid = _insert_trade(env, sell_order_id=oid, buy_order_id=buy_oid, settlement_state="locked")

    _purge(env)
    assert _order_row(env, oid) is not None, "the filled order must survive while a live trade needs its lock hash"

    # the seller registers a payout address late
    conn = _exdb(env)
    conn.execute(
        "INSERT INTO node_registry (address, eth_address, status, label) VALUES (?, ?, 'registered', 'seller')",
        (SELLER_AIT, SELLER_ETH),
    )
    conn.commit()
    conn.close()

    esd._ensure_trade_rows(_cfg(env))
    row = get_exchange_settlement("trade", tid)
    assert row is not None, "the settlement row must be created once the payout address exists"
    assert str(row["lock_tx_hash"]).lower() == LOCK.lower(), (
        f"the row must carry the order's lock hash, got {row['lock_tx_hash']}"
    )


# ---------------------------------------------------------------------------
# Resolution write-back + purge lifecycle
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p4_resolution_writes_back_and_order_becomes_purgeable(env):
    """Positive lifecycle: scan resolves a cancelled order's remainder —
    the write-back lands on the order BEFORE the terminal mark — and the
    next purge may then delete it."""
    oid = _insert_order(env, status="cancelled")
    _set_created(env, "orders", oid, 40)
    _insert_trade(env, sell_order_id=oid, settlement_state="settled")

    stats = {"refunds": 0}
    await esm._refund_stranded_locks(_cfg(env), stats)
    order = _order_row(env, oid)
    assert order is not None
    resolved_at = order["lock_resolved_at"] if "lock_resolved_at" in order.keys() else None
    assert resolved_at is not None, "the scan must write the lock resolution back onto the order"
    assert monitor_mark(f"straylock:{oid}") is not None, "the terminal scan mark still lands"

    deleted = _purge(env)
    assert deleted["orders"] >= 1, "a lock-resolved terminal order IS purgeable — retention still works"
    assert _order_row(env, oid) is None


@pytest.mark.asyncio
async def test_p5_unbacked_orders_purge_as_before(env):
    """Control: orders without a lock backing have nothing to account
    for — the retention gate must not hold them."""
    oid = _insert_order(env, status="cancelled", backing_tx_hash=None, locked_ticks=None)
    _set_created(env, "orders", oid, 40)
    deleted = _purge(env)
    assert deleted["orders"] >= 1
    assert _order_row(env, oid) is None


@pytest.mark.asyncio
async def test_p6_orphaned_trades_purge_once_order_gone(env):
    """Control/convergence: once the order is gone the trades it was
    protecting become orphans and purge on the next sweep — retention
    converges rather than pinning rows forever."""
    oid = _insert_order(env, status="cancelled")
    _set_created(env, "orders", oid, 40)
    tid = _insert_trade(env, sell_order_id=oid, settlement_state="settled")
    _set_created(env, "trades", tid, 95)

    stats = {"refunds": 0}
    await esm._refund_stranded_locks(_cfg(env), stats)
    _purge(env)
    assert _order_row(env, oid) is None, "resolved order purged"
    assert _trade_row(env, tid) is None, "the orphaned terminal trade purges in the same sweep"


# ---------------------------------------------------------------------------
# Endpoint mechanics
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p7_lock_resolved_endpoint_idempotent_first_wins(env):
    """The endpoint is idempotent (repost-after-crash correctness): the
    first resolution timestamp wins, a repeat post still answers 200."""
    oid = _insert_order(env, status="cancelled")
    status1, body1 = _drive_real_lock_resolved(env["exchange_db"], {"event": "order_lock_resolved", "order_id": oid})
    assert status1 == 200, f"first post: {status1} {body1}"
    first = _order_row(env, oid)["lock_resolved_at"]
    assert first is not None
    status2, _body2 = _drive_real_lock_resolved(env["exchange_db"], {"event": "order_lock_resolved", "order_id": oid})
    assert status2 == 200, "the repost must be a 200 no-op, not an error"
    assert _order_row(env, oid)["lock_resolved_at"] == first, "first-wins timestamp"
    missing, _ = _drive_real_lock_resolved(env["exchange_db"], {"event": "order_lock_resolved", "order_id": 99999})
    assert missing == 404
    bad, _ = _drive_real_lock_resolved(env["exchange_db"], {"event": "order_lock_resolved", "order_id": "x"})
    assert bad == 400


# ---------------------------------------------------------------------------
# Ordering + migration
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p8_writeback_failure_leaves_order_unmarked(env):
    """Post-then-mark: a transient refusal of the write-back post means NO
    straylock mark — the order is retried next poll instead of being
    skipped forever with its resolution never recorded exchange-side."""
    oid = _insert_order(env, status="cancelled")
    _insert_trade(env, sell_order_id=oid, settlement_state="settled")
    env["post_fail_events"].add("order_lock_resolved")

    stats = {"refunds": 0}
    await esm._refund_stranded_locks(_cfg(env), stats)
    assert monitor_mark(f"straylock:{oid}") is None, (
        "the terminal mark must not land when the write-back failed — "
        "a marked order is never rescanned, so its resolution could never be recorded"
    )


@pytest.mark.asyncio
async def test_p9_historically_resolved_order_reposts_writeback(env):
    """Migration: an order already straylock-marked before this fix (no
    write-back was ever posted) gets the resolution posted on the next
    scan — the retention gate becomes effective for the historical fleet."""
    oid = _insert_order(env, status="cancelled")
    _insert_trade(env, sell_order_id=oid, settlement_state="settled")
    insert_monitor_mark(f"straylock:{oid}", outcome="refunding")

    await esm._refund_stranded_locks(_cfg(env), {})
    order = _order_row(env, oid)
    resolved_at = order["lock_resolved_at"] if order is not None and "lock_resolved_at" in order.keys() else None
    assert resolved_at is not None, "the scan must re-post the resolution for pre-marked orders"
