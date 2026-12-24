"""ETH-8 phase 3 (C5) — the wallet-side exchange settlement monitor.

Throwaway DBs only (bridge_deposits.db + a real exchange.db under
tmp_path); chain/ETH RPC calls are stubbed at the module seams and the
loopback endpoint is stubbed at ``_post_event`` — no network, no live
ledger, no keys.
"""

import asyncio
import json
import logging
import sqlite3
from decimal import Decimal
from pathlib import Path

from aitbc.security.encryption import encrypt_value
from typing import Any
from unittest.mock import patch

import pytest

from wallet_app.bridge import bridge_db
from wallet_app.bridge import bridge_withdraw_monitor as wdm
from wallet_app.bridge import exchange_settlement_driver as esd
from wallet_app.bridge import exchange_settlement_monitor as esm
from wallet_app.bridge import sell_escrow_monitor as sellmon
from wallet_app.bridge.bridge_db import (
    get_exchange_settlement,
    get_sell_lock_by_ait_tx_hash,
    init_db,
    insert_exchange_prepay_deposit,
    insert_exchange_settlement,
    insert_monitor_mark,
    insert_sell_lock,
    monitor_mark,
    update_exchange_settlement,
)

# Throwaway test keys — generated constants, never real material.
TEST_ETH_PRIVATE_KEY = "0x" + "11" * 32
TEST_ETH_ADDRESS = "0x19E7E376E7C213B7E7e7e46cc70A5dD086DAff2A"
TEST_ESCROW_KEY = "0x" + "22" * 32
_ESCROW_PASSWORD = "test-escrow-pass"
TEST_TREASURY = "0x3333333333333333333333333333333333333333"
BUYER_AIT = "0x4444444444444444444444444444444444444444"
SELLER_AIT = "0x5555555555555555555555555555555555555555"
SELLER_ETH = "0xCf1719140054AB3fD52ce8aa3128dec9317426E3"


def _escrow_address() -> str:
    from eth_keys import keys as eth_keys

    return eth_keys.PrivateKey(bytes.fromhex("22" * 32)).public_key.to_checksum_address()


def _eth_rpc_stub(
    receipts: dict[str, Any] | None = None,
    nonces: dict[str, int] | None = None,
    block: int = 500,
    blocks: dict[int, Any] | None = None,
    block_fetch_errors: bool = False,
):
    # #5092: ``eth_getBlockByNumber`` serves realistically timestamped EMPTY
    # blocks by default — a clean chain the first-release restore scan walks
    # honestly in every release drive. ``blocks`` scripts evidence per
    # height; ``block_fetch_errors`` simulates mid-scan rpc failure.
    receipts = receipts if receipts is not None else {}
    nonces = nonces if nonces is not None else {"latest": 0, "pending": 0}
    blocks = blocks if blocks is not None else {}

    async def _stub(method: str, params: list[Any]) -> Any:
        if method == "eth_getTransactionReceipt":
            return receipts.get(params[0])
        if method == "eth_getTransactionByHash":
            return None
        if method == "eth_blockNumber":
            return hex(block)
        if method == "eth_getTransactionCount":
            return hex(nonces.get(params[1], 0))
        if method == "eth_estimateGas":
            return hex(21_000)
        if method == "eth_getBlockByNumber":
            if block_fetch_errors:
                raise RuntimeError("block fetch failed")
            return _eth_block_view(blocks, block, params)
        raise AssertionError(f"unexpected eth_rpc call {method}")

    return _stub


def _eth_block_view(blocks: dict[int, Any], head: int, params: list[Any]) -> dict:
    """One block view for the eth rpc stub — unscripted heights exist and
    are empty, with deterministic timestamps dense enough that the
    first-release scan's horizon arithmetic terminates inside the harness
    chain (#5092)."""
    import time

    num = int(params[0], 16)
    scripted = blocks.get(num)
    default_ts = int(time.time()) - (head - num) * 12
    if scripted is None:
        return {"timestamp": hex(default_ts), "transactions": []}
    return {
        "timestamp": hex(scripted.get("timestamp", default_ts)),
        "transactions": scripted.get("transactions", []),
    }


def _sell_lock_tx_stub(state: dict[str, Any]):
    """#2888/#2889 canonical-recheck stub for ``_fetch_tx_by_hash``: default =
    the chain seals every queried tx 'confirmed' at height 1 (deep enough for
    any seal-depth gate); ``state["canonical_txs"]`` overrides per-test
    (None = reorged out, dict = re-sealed/mempool/failed view)."""

    async def _fetch_tx(tx_hash: str) -> dict | None:
        canon = state.setdefault("canonical_txs", {})
        if tx_hash in canon:
            return canon[tx_hash]
        return {"tx_hash": tx_hash, "status": "confirmed", "block_height": 1, "block_hash": None}

    return _fetch_tx


def _escrow_scan_page_stub(state):
    """#5019: page-level scan stub driving the REAL scan machinery — the scan
    itself feeds the durable scan inbox exactly as in production, so tests
    exercise the cursor + inbox path rather than a replaced scan."""

    async def _transfers_page(address: str, *, limit: int, before_id: int | None = None) -> list[dict]:
        txs = state.setdefault("transfers", [])
        for pos, t in enumerate(txs):
            t.setdefault("transaction_id", pos + 1)
        rows = [t for t in txs if before_id is None or t["transaction_id"] < before_id]
        return sorted(rows, key=lambda t: -t["transaction_id"])[:limit]

    return _transfers_page


async def _default_chain_block(height: int):
    # #5092: the first-release restore scan reads the inbound lock
    # block's timestamp as its chain-truth horizon — the realistic
    # default is that the block exists with a current timestamp.
    # Never leave this seam unstubbed: an httpx call to the
    # "localhost:0" dead URL is NOT dead on live nodes (port 0 is
    # falsy — httpx connects to port 80, proxying the real chain RPC).
    from datetime import UTC, datetime

    return {"height": height, "hash": "0x" + "bb" * 32, "timestamp": datetime.now(UTC).isoformat()}


async def _pool_proven_free_stub(get: Any, **kwargs: Any) -> tuple[list, None]:
    """Default pool view for harnesses that predate the #5220 probe: proven
    free. Tests exercising the probe script their own seam."""
    return [], None


@pytest.fixture
def exchange_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Settlement-monitor environment: throwaway bridge + exchange DBs,
    escrow/signer configured, all chain/ETH seams stubbed, and _post_event
    captured so tests can drive the endpoint's answers."""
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
    # #3336: release lanes are hub-only — tests play the hub role.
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

    async def _coro(value):
        return value

    state: dict[str, Any] = {
        "posts": [],
        "post_responses": {},  # event -> (status, body) override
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
    monkeypatch.setattr(wdm, "_eth_rpc", _eth_rpc_stub(receipts=state["receipts"], nonces=state["nonces"]))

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

    async def _post_event(cfg: esm.ExchangeCfg, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        state["posts"].append(dict(payload))
        override = state["post_responses"].get(payload.get("event"))
        if override is not None:
            return override
        return 200, {"ok": True}

    monkeypatch.setattr(wdm, "_broadcast_release_tx", _broadcast)
    monkeypatch.setattr(sellmon, "_broadcast_ait_tx", _ait_broadcast)
    monkeypatch.setattr(sellmon, "_account_view", _account_view)

    monkeypatch.setattr(sellmon, "_fetch_transfers_page", _escrow_scan_page_stub(state))
    # #5220 seam architecture: the pool probe beside the sealed scan,
    # proven-free by default — these pins exercise the sealed-list paths.
    monkeypatch.setattr(esd, "pending_mempool_txs", _pool_proven_free_stub, raising=False)
    monkeypatch.setattr(sellmon, "_fetch_escrow_below", _no_escrow_below)
    monkeypatch.setattr(sellmon, "_fetch_tx_by_hash", _sell_lock_tx_stub(state))

    monkeypatch.setattr(sellmon, "_fetch_block_by_height", _default_chain_block)
    monkeypatch.setattr(sellmon, "_chain_height", _height)
    monkeypatch.setattr(esm, "_post_event", _post_event)
    monkeypatch.setattr(esm, "_db_initialized", False)
    monkeypatch.setattr(esm, "_exchange_polling_enabled", True)
    # #5016: the absence-verdict counter must never leak evidence across tests.
    esd._inbound_absent_counts.clear()

    with patch("wallet_app.bridge.bridge_db.DB_PATH", str(bridge_db_path)):
        init_db()
        # Real exchange schema via the app's own init_db.
        from apps.exchange.simple_exchange import db as exchange_db_mod

        exchange_db_mod.init_db()
        state["escrow"] = escrow
        state["exchange_db"] = str(exchange_db_path)
        yield state


def _cfg(env) -> esm.ExchangeCfg:
    return esm._exchange_config()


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
        "funded_state": "unfunded",
        "expiry_height": None,
        "backing_tx_hash": None,
        "locked_ticks": None,
        "seller_eth_address": None,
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


def _lock_tx(order_id, tx_hash: str, sender: str, units: int, sealed: bool = True) -> dict[str, Any]:
    return {
        "tx_hash": tx_hash,
        "sender": sender,
        "recipient": None,  # filled by the caller with the escrow address
        "value": units,
        "block_height": 600 if sealed else None,
        "status": "confirmed",
        "payload": {"sell_quote": order_id},
        "nonce": 0,
    }


_TRADE_INSERT_KEYS = {
    "buy_order_id",
    "sell_order_id",
    "buyer_address",
    "seller_address",
    "seller_eth_address",
    "amount_ait",
    "lock_tx_hash",
    "eth_amount",
    "fee_ait",
}
_TRADE_UPDATE_KEYS = {
    "eth_tx_hash",
    "release_nonce",
    "settle_ait_tx_hash",
    "settle_fee_tx_hash",
    "refund_tx_hash",
    "escrow_out_nonce",
    "escrow_out_tx",
    "error",
}


def _trade_row(ref_id: int = 1, **over) -> dict[str, Any]:
    """Insert a real 'trade' settlement row (defaults: 10 AIT / 0.001 ETH /
    0.05 fee, buyer+seller fixtures) then push it to the requested status —
    the driver handlers only ever act on persisted rows."""
    insert_kwargs = {k: over.pop(k) for k in list(over) if k in _TRADE_INSERT_KEYS}
    insert_kwargs.setdefault("buy_order_id", 10)
    insert_kwargs.setdefault("sell_order_id", 20)
    insert_kwargs.setdefault("buyer_address", BUYER_AIT)
    insert_kwargs.setdefault("seller_address", SELLER_AIT)
    insert_kwargs.setdefault("seller_eth_address", SELLER_ETH)
    insert_kwargs.setdefault("amount_ait", Decimal("10"))
    insert_kwargs.setdefault("eth_amount", Decimal("0.001"))
    insert_kwargs.setdefault("fee_ait", Decimal("0.05"))
    # #3379: real trade rows carry the inbound lock anchor — the canonical
    # recheck stub seals any hash deep enough, so the default keeps the
    # anchor-present path (the common case) under test. Anchor-less rows
    # are pinned separately in test_exchange_missing_lock_anchor_3379.
    insert_kwargs.setdefault("lock_tx_hash", "0x" + "00" * 32)
    status = over.pop("status", "locked")
    update_kwargs = {k: over.pop(k) for k in list(over) if k in _TRADE_UPDATE_KEYS}
    sid = insert_exchange_settlement("trade", ref_id, **insert_kwargs)
    assert sid
    if status != "locked" or update_kwargs:
        update_exchange_settlement(sid, status, **update_kwargs)
    row = get_exchange_settlement("trade", ref_id)
    assert row is not None
    return row


# ---------------------------------------------------------------------------
# Pure helpers
# ---------------------------------------------------------------------------


class TestHelpers:
    def test_exchange_order_id_parsing(self):
        assert esm._exchange_order_id(42) == 42
        assert esm._exchange_order_id("42") == 42
        assert esm._exchange_order_id("sellq_abcdef") is None
        assert esm._exchange_order_id(True) is None
        assert esm._exchange_order_id(None) is None
        assert esm._exchange_order_id("0x42") is None
        assert esm._exchange_order_id(4.2) is None
        # #2892: order ids are positive rowids — 0/negatives used to pass
        # verbatim and -N aliased the +N remainder-refund namespace.
        assert esm._exchange_order_id(-1) is None
        assert esm._exchange_order_id(-123) is None
        assert esm._exchange_order_id(0) is None
        assert esm._exchange_order_id("0") is None
        assert esm._exchange_order_id("-123") is None
        # #3050: leading zeros still parse to a positive id; all-zero
        # digit strings do not — "007" is order 7, "00" is nobody's order.
        assert esm._exchange_order_id("007") == 7
        assert esm._exchange_order_id("00") is None

    def test_units_to_ticks_floors(self):
        # 1 AIT = 36e6 units = 1e8 ticks exactly.
        assert esm._units_to_ticks(36_000_000) == 100_000_000
        # A fractional tick can never round the cover upward.
        assert esm._units_to_ticks(36_000_001) == 100_000_002
        assert esm._units_to_ticks(35_999_999) == 99_999_997
        assert esm._units_to_ticks(0) == 0

    def test_mirror_path_bfs(self):
        assert esm._mirror_path("locked", "settling") == ["releasing", "released", "settling"]
        assert esm._mirror_path("locked", "refunded") == ["releasing", "refund_pending", "refunding", "refunded"]
        assert esm._mirror_path("locked", "locked") == []
        assert esm._mirror_path("settled", "refunded") is None  # terminal — no path
        assert esm._mirror_path("released", "releasing") is None  # backwards — no path
        # #3366: 'failed' (write-off) is a direct edge from the
        # pre-release states only — never from past the release decision.
        assert esm._mirror_path("locked", "failed") == ["failed"]
        assert esm._mirror_path("queued_reserve", "failed") == ["failed"]
        assert esm._mirror_path("releasing", "failed") is None
        assert esm._mirror_path("needs_review", "failed") is None

    def test_mirror_map_parity(self):
        """The wallet-side replay map must match the endpoint's forward map
        — drift would replay a path the mirror then refuses."""
        from apps.exchange.simple_exchange.handlers.exchange import _TRADE_STATE_FORWARD

        assert esm._MIRROR_FORWARD == _TRADE_STATE_FORWARD

    def test_norm_tx_hash(self):
        """Gap 4: hash equality is spelling-insensitive — case and the 0x
        prefix never change which chain artifact is meant."""
        assert esm._norm_tx_hash("0xDeAdBeEf") == "deadbeef"
        assert esm._norm_tx_hash("deadbeef") == "deadbeef"
        assert esm._norm_tx_hash("0XAB12") == "ab12"
        assert esm._norm_tx_hash(None) == "" and esm._norm_tx_hash("") == ""

    def test_lock_refund_ref_id_range(self):
        """Squat fix: the fallback ref_id is deterministic per lock, bounded
        below −2**59, and disjoint from every ±order_id / trade id — no
        reader can mistake it for an order id."""
        for h in ("0xdeadbeef", "0x" + "0" * 14 + "1", "0x" + "f" * 15, "0x1234", "0x" + "a" * 64):
            rid = esm._lock_refund_ref_id(h)
            assert -(1 << 60) <= rid <= -(1 << 59), (h, rid)
        # Case/prefix respellings of one lock derive the same id (dedup-safe).
        assert esm._lock_refund_ref_id("0xDeAdBeEf") == esm._lock_refund_ref_id("deadbeef")
        # Far below any plausible order id — never confusable with ±order_id.
        assert esm._lock_refund_ref_id("0x1234") < -(1 << 59) < -(2**31)
        # Fails closed (CLEAN-1): empty or non-hex input returns None
        # instead of raising ValueError inside int(..., 16).
        assert esm._lock_refund_ref_id("") is None
        assert esm._lock_refund_ref_id("0xZZZZ") is None
        assert esm._lock_refund_ref_id(None) is None


# ---------------------------------------------------------------------------
# Lane 1 — escrow lock scan
# ---------------------------------------------------------------------------


class TestLockScan:
    @pytest.mark.asyncio
    async def test_fresh_lock_posts_order_funded(self, exchange_env):
        cfg = _cfg(exchange_env)
        oid = _insert_order(exchange_env, order_type="SELL", funded_state="unfunded")
        lock = _lock_tx(oid, "0xlock1", SELLER_AIT, 3_636_000_000)
        lock["recipient"] = exchange_env["escrow"]
        exchange_env["transfers"].append(lock)
        stats = await esm._scan_order_locks(cfg, head=1000)
        assert stats["funded"] == 1
        post = exchange_env["posts"][-1]
        assert post["event"] == "order_funded" and post["order_id"] == oid
        assert post["backing_tx_hash"] == "0xlock1" and post["head"] == 1000
        # 3.636e9 units = 101 AIT -> 101e8 ticks exactly.
        assert post["locked_ticks"] == 10_100_000_000
        mark = monitor_mark("lock:0xlock1")
        assert mark is not None and mark["outcome"] == "funded"

    @pytest.mark.asyncio
    async def test_failed_sealed_lock_is_never_funded(self, exchange_env):
        """#1916: a lock TRANSFER sealed with status='failed' carries
        block_height but moved no AIT — order_funded against it would mark
        an order backed by nothing."""
        cfg = _cfg(exchange_env)
        oid = _insert_order(exchange_env, order_type="SELL", funded_state="unfunded")
        lock = _lock_tx(oid, "0xfailedlock", SELLER_AIT, 3_636_000_000)
        lock["status"] = "failed"
        lock["recipient"] = exchange_env["escrow"]
        exchange_env["transfers"].append(lock)
        stats = await esm._scan_order_locks(cfg, head=1000)
        assert stats["funded"] == 0
        assert stats["scanned"] == 0
        assert not any(p["event"] == "order_funded" for p in exchange_env["posts"])

    @pytest.mark.asyncio
    async def test_marked_lock_is_not_reposted(self, exchange_env):
        cfg = _cfg(exchange_env)
        oid = _insert_order(exchange_env, funded_state="unfunded")
        lock = _lock_tx(oid, "0xlock2", SELLER_AIT, 360_000_000)
        lock["recipient"] = exchange_env["escrow"]
        exchange_env["transfers"].append(lock)
        await esm._scan_order_locks(cfg, head=1000)
        await esm._scan_order_locks(cfg, head=1000)
        funded_posts = [p for p in exchange_env["posts"] if p["event"] == "order_funded"]
        assert len(funded_posts) == 1

    @pytest.mark.asyncio
    async def test_lock_on_taken_order_creates_order_refund(self, exchange_env):
        cfg = _cfg(exchange_env)
        oid = _insert_order(
            exchange_env,
            funded_state="funded",
            backing_tx_hash="0xfirst",
            locked_ticks=1_000_000_000,
        )
        stray = _lock_tx(oid, "0xsecond", "0x6666666666666666666666666666666666666666", 72_000_000)
        stray["recipient"] = exchange_env["escrow"]
        exchange_env["transfers"].append(stray)
        stats = await esm._scan_order_locks(cfg, head=1000)
        assert stats["refunds"] == 1
        # Inbound-lock refunds key on −order_id so they never squat the
        # owner's +order_id remainder-refund row (ETH-JOIN fixup).
        row = get_exchange_settlement("order_refund", -oid)
        assert row is not None and row["status"] == "locked"
        # The refund targets the lock's sender, not the order owner.
        assert row["seller_address"] == "0x6666666666666666666666666666666666666666"
        assert Decimal(str(row["amount_ait"])) == Decimal("2")
        assert monitor_mark("lock:0xsecond")["outcome"] == "refunding"

    @pytest.mark.asyncio
    async def test_negative_sell_quote_cannot_squat_remainder_refund(self, exchange_env):
        """#2892: ``payload.sell_quote = -N`` (JSON int) parsed as order_id=-N;
        the inbound-refund ref_id convention ``-order_id`` then produced
        ``+N`` — squatting order N's remainder-refund slot so the real
        remainder refund was never created. Non-positive ids are not order
        ids: the lock is ignored like any non-exchange transfer."""
        cfg = _cfg(exchange_env)
        victim = _insert_order(
            exchange_env,
            order_type="SELL",
            funded_state="funded",
            backing_tx_hash="0xfirst",
            locked_ticks=1_000_000_000,
        )
        evil = _lock_tx(-victim, "0xevilneg", "0x6666666666666666666666666666666666666666", 72_000_000)
        evil["recipient"] = exchange_env["escrow"]
        exchange_env["transfers"].append(evil)

        stats = await esm._scan_order_locks(cfg, head=1000)

        assert stats["scanned"] == 0
        assert stats["refunds"] == 0
        # Neither namespace may hold a row for the victim order.
        assert get_exchange_settlement("order_refund", victim) is None
        assert get_exchange_settlement("order_refund", -victim) is None

    @pytest.mark.asyncio
    async def test_sell_ledgered_lock_is_never_processed(self, exchange_env):
        """#3343 reverse direction: a lock the sell lane already ledgered
        (claimed while EXCHANGE_SETTLEMENT_ENABLED was off) is skipped —
        first durable claim wins; the exchange lane must not fund or
        refund AIT the sell lane owns."""
        cfg = _cfg(exchange_env)
        oid = _insert_order(exchange_env, order_type="SELL", funded_state="unfunded")
        lock = _lock_tx(oid, "0xsellclaimed", SELLER_AIT, 3_636_000_000)
        lock["recipient"] = exchange_env["escrow"]
        exchange_env["transfers"].append(lock)
        insert_sell_lock(
            ait_tx_hash="0xsellclaimed",
            shop_ait_address=SELLER_AIT,
            amount_ait=Decimal("101"),
            status="locked",
            locked_height=600,
        )

        stats = await esm._scan_order_locks(cfg, head=1000)

        assert stats["scanned"] == 0 and stats["funded"] == 0 and stats["refunds"] == 0
        assert not exchange_env["posts"]
        # The exchange lane must not even mark it — the sell row is the claim.
        assert monitor_mark("lock:0xsellclaimed") is None

    @pytest.mark.asyncio
    async def test_sellq_locks_are_ignored(self, exchange_env):
        cfg = _cfg(exchange_env)
        tx = _lock_tx(None, "0xsellq", SELLER_AIT, 36_000_000)
        tx["recipient"] = exchange_env["escrow"]
        tx["payload"] = {"sell_quote": "sellq_abc123"}
        exchange_env["transfers"].append(tx)
        stats = await esm._scan_order_locks(cfg, head=1000)
        assert stats["scanned"] == 0 and stats["funded"] == 0

    @pytest.mark.asyncio
    @pytest.mark.parametrize("status_code", [401, 403, 500, 503])
    async def test_refused_order_funded_is_unmarked_and_retried(self, exchange_env, status_code):
        """A non-terminal refusal (5xx/401/403/flag-off 503) must never mark
        the lock — marking would strand escrowed AIT with no refund row. The
        poll counts it under http_refused and retries next poll; a recovered
        endpoint still funds the same lock."""
        cfg = _cfg(exchange_env)
        oid = _insert_order(exchange_env, order_type="SELL", funded_state="unfunded")
        lock = _lock_tx(oid, "0xhttpfail", SELLER_AIT, 3_636_000_000)
        lock["recipient"] = exchange_env["escrow"]
        exchange_env["transfers"].append(lock)
        exchange_env["post_responses"]["order_funded"] = (status_code, {"error": "refused"})
        stats = await esm._scan_order_locks(cfg, head=1000)
        assert stats["http_refused"] == 1 and stats["funded"] == 0
        assert monitor_mark("lock:0xhttpfail") is None
        assert get_exchange_settlement("order_refund", oid) is None
        assert get_exchange_settlement("order_refund", -oid) is None
        # Next poll hits a recovered endpoint → the same lock funds.
        exchange_env["post_responses"].pop("order_funded")
        stats = await esm._scan_order_locks(cfg, head=1000)
        assert stats["funded"] == 1
        assert monitor_mark("lock:0xhttpfail")["outcome"] == "funded"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("status_code", [400, 404, 409])
    async def test_terminal_refusal_still_refunds_and_marks(self, exchange_env, status_code):
        """400 (deterministic refusal — #3370) / 404 (order gone) / 409 (lock
        under cover) stay terminal: the lock is refunded to its sender
        (ref_id −oid) and marked."""
        cfg = _cfg(exchange_env)
        oid = _insert_order(exchange_env, order_type="SELL", funded_state="unfunded")
        lock = _lock_tx(oid, f"0xgone{status_code}", SELLER_AIT, 72_000_000)
        lock["recipient"] = exchange_env["escrow"]
        exchange_env["transfers"].append(lock)
        exchange_env["post_responses"]["order_funded"] = (status_code, {"error": "terminal"})
        stats = await esm._scan_order_locks(cfg, head=1000)
        assert stats["refunds"] == 1
        assert monitor_mark(f"lock:0xgone{status_code}")["outcome"] == "refunding"
        row = get_exchange_settlement("order_refund", -oid)
        assert row is not None and row["seller_address"] == SELLER_AIT

    @pytest.mark.asyncio
    async def test_buy_order_lock_refunds_without_posting(self, exchange_env):
        """#3370: a lock naming the owner's own open, unfunded BUY order
        passes the open+unfunded+owner check but order_funded only applies
        to SELL orders — the exchange's deterministic 400 was treated as
        transient, so the lock was never refunded, never ledgered, and
        re-posted every poll. Non-SELL orders now go straight to the
        lock-refund path: no post, an order_refund row, a terminal mark."""
        cfg = _cfg(exchange_env)
        oid = _insert_order(exchange_env, order_type="BUY", funded_state="unfunded")
        lock = _lock_tx(oid, "0xbuylock", SELLER_AIT, 72_000_000)
        lock["recipient"] = exchange_env["escrow"]
        exchange_env["transfers"].append(lock)

        stats = await esm._scan_order_locks(cfg, head=1000)

        assert stats["refunds"] == 1 and stats["funded"] == 0 and stats["http_refused"] == 0
        assert not any(p["event"] == "order_funded" for p in exchange_env["posts"])
        assert monitor_mark("lock:0xbuylock")["outcome"] == "refunding"
        row = get_exchange_settlement("order_refund", -oid)
        assert row is not None and row["seller_address"] == SELLER_AIT
        assert Decimal(str(row["amount_ait"])) == Decimal("2")

        # Marked terminal — a re-poll posts nothing and writes no rows.
        conn = bridge_db._connect_db()
        n_rows = conn.execute("SELECT COUNT(*) FROM exchange_settlements").fetchone()[0]
        conn.close()
        stats = await esm._scan_order_locks(cfg, head=1000)
        assert stats["refunds"] == 0 and stats["funded"] == 0 and stats["http_refused"] == 0
        conn = bridge_db._connect_db()
        assert conn.execute("SELECT COUNT(*) FROM exchange_settlements").fetchone()[0] == n_rows
        conn.close()

    @pytest.mark.asyncio
    async def test_buy_order_stranger_lock_refunds_to_sender(self, exchange_env):
        """#3370: the non-SELL refund path is not owner-gated — a stranger's
        lock on a BUY order refunds to its sender like any other stray."""
        cfg = _cfg(exchange_env)
        stranger = "0x6666666666666666666666666666666666666666"
        oid = _insert_order(exchange_env, order_type="BUY", funded_state="unfunded")
        lock = _lock_tx(oid, "0xbuystray", stranger, 72_000_000)
        lock["recipient"] = exchange_env["escrow"]
        exchange_env["transfers"].append(lock)

        stats = await esm._scan_order_locks(cfg, head=1000)

        assert stats["refunds"] == 1 and stats["funded"] == 0
        assert not any(p["event"] == "order_funded" for p in exchange_env["posts"])
        row = get_exchange_settlement("order_refund", -oid)
        assert row is not None and row["seller_address"] == stranger
        assert monitor_mark("lock:0xbuystray")["outcome"] == "refunding"

    @pytest.mark.asyncio
    async def test_recorded_reobserve_normalizes_hash_spelling(self, exchange_env):
        """Gap 4: the funded lock re-observed on later polls matches
        backing_tx_hash independent of case/prefix — a spelling change must
        not drop it into the refund lane and sweep the order's backing."""
        cfg = _cfg(exchange_env)
        oid = _insert_order(
            exchange_env,
            order_type="SELL",
            status="open",
            funded_state="funded",
            backing_tx_hash="0xDeAdBeEf",
            locked_ticks=1_000_000_000,
        )
        lock = _lock_tx(oid, "0xdeadbeef", SELLER_AIT, 36_000_000)
        lock["recipient"] = exchange_env["escrow"]
        exchange_env["transfers"].append(lock)
        stats = await esm._scan_order_locks(cfg, head=1000)
        assert stats["refunds"] == 0
        assert monitor_mark("lock:0xdeadbeef")["outcome"] == "recorded"
        assert get_exchange_settlement("order_refund", -oid) is None

    @pytest.mark.asyncio
    async def test_owner_under_cover_refund_survives_stranger_squat(self, exchange_env):
        """Squat residual: a stranger's dust lock holds −order_id, then the
        owner's own under-cover lock still gets its refund — keyed on a
        lock-hash ref_id below −2**59. A second stranger lock afterwards
        stays 'duplicate' (the one-per-order bound for non-owners)."""
        cfg = _cfg(exchange_env)
        stranger = "0x6666666666666666666666666666666666666666"
        oid = _insert_order(exchange_env, order_type="SELL", funded_state="unfunded")
        for tx_hash, sender in (("0x0bb1", stranger), ("0x0aa1", SELLER_AIT)):
            lock = _lock_tx(oid, tx_hash, sender, 36_000_000)
            lock["recipient"] = exchange_env["escrow"]
            exchange_env["transfers"].append(lock)
        exchange_env["post_responses"]["order_funded"] = (409, {"error": "lock under cover"})
        stats = await esm._scan_order_locks(cfg, head=1000)
        assert stats["refunds"] == 2
        # −oid still belongs to the stranger's dust refund.
        stray_row = get_exchange_settlement("order_refund", -oid)
        assert stray_row is not None and stray_row["seller_address"] == stranger
        # The owner's refund landed on the deterministic lock-keyed ref_id.
        lock_ref = esm._lock_refund_ref_id("0x0aa1")
        assert lock_ref < -(1 << 59)
        owner_row = get_exchange_settlement("order_refund", lock_ref)
        assert owner_row is not None and owner_row["seller_address"] == SELLER_AIT
        assert monitor_mark("lock:0x0aa1")["outcome"] == "refunding"
        # A second stranger lock stays a logged duplicate — bound unchanged.
        extra = _lock_tx(oid, "0x0cc1", stranger, 36_000_000)
        extra["recipient"] = exchange_env["escrow"]
        exchange_env["transfers"].append(extra)
        stats = await esm._scan_order_locks(cfg, head=1000)
        assert stats["refunds"] == 0
        assert monitor_mark("lock:0x0cc1")["outcome"] == "duplicate"
        # Re-polling creates no new rows — marks dedupe every lock.
        conn = bridge_db._connect_db()
        n_rows = conn.execute("SELECT COUNT(*) FROM exchange_settlements").fetchone()[0]
        conn.close()
        await esm._scan_order_locks(cfg, head=1000)
        conn = bridge_db._connect_db()
        assert conn.execute("SELECT COUNT(*) FROM exchange_settlements").fetchone()[0] == n_rows
        conn.close()

    @pytest.mark.asyncio
    async def test_below_fee_stranger_lock_creates_no_row(self, exchange_env):
        """A stranger's lock at/below the sweep fee is worth less than its
        refund — no order_refund row; the lock marks terminal 'below_fee'
        (CLEAN-1) so the lane never retries it."""
        cfg = _cfg(exchange_env)
        stranger = "0x6666666666666666666666666666666666666666"
        oid = _insert_order(
            exchange_env,
            funded_state="funded",
            backing_tx_hash="0xfirst",
            locked_ticks=1_000_000_000,
        )
        dust = _lock_tx(oid, "0xdust1", stranger, 36_000)  # 0.001 AIT < 0.01 fee
        dust["recipient"] = exchange_env["escrow"]
        exchange_env["transfers"].append(dust)
        stats = await esm._scan_order_locks(cfg, head=1000)
        assert stats["refunds"] == 0
        assert get_exchange_settlement("order_refund", -oid) is None
        assert monitor_mark("lock:0xdust1")["outcome"] == "below_fee"

    @pytest.mark.asyncio
    async def test_below_fee_owner_lock_no_row_on_either_insert(self, exchange_env):
        """A sub-fee owner lock must not get the -order_id row OR the
        lock-keyed fallback — the check precedes both inserts even when
        the -order_id slot is already held."""
        cfg = _cfg(exchange_env)
        oid = _insert_order(exchange_env, order_type="SELL", funded_state="unfunded")
        # Hold the -order_id slot so a missing bound would try the fallback.
        insert_exchange_settlement(
            "order_refund",
            -oid,
            seller_address="0x6666666666666666666666666666666666666666",
            amount_ait=Decimal("1"),
            fee_ait=Decimal(0),
        )
        dust = _lock_tx(oid, "0xdust2", SELLER_AIT, 36_000)
        dust["recipient"] = exchange_env["escrow"]
        exchange_env["transfers"].append(dust)
        exchange_env["post_responses"]["order_funded"] = (409, {"error": "lock under cover"})
        stats = await esm._scan_order_locks(cfg, head=1000)
        assert stats["refunds"] == 0
        conn = bridge_db._connect_db()
        assert conn.execute("SELECT COUNT(*) FROM exchange_settlements").fetchone()[0] == 1
        conn.close()
        assert monitor_mark("lock:0xdust2")["outcome"] == "below_fee"

    @pytest.mark.asyncio
    async def test_just_above_fee_owner_lock_still_uses_fallback(self, exchange_env):
        """The bound is at the fee, not above it: an owner lock barely over
        the sweep fee whose -order_id slot is held still refunds via the
        lock-keyed fallback."""
        cfg = _cfg(exchange_env)
        oid = _insert_order(exchange_env, order_type="SELL", funded_state="unfunded")
        insert_exchange_settlement(
            "order_refund",
            -oid,
            seller_address="0x6666666666666666666666666666666666666666",
            amount_ait=Decimal("1"),
            fee_ait=Decimal(0),
        )
        lock = _lock_tx(oid, "0x0aa2", SELLER_AIT, 720_000)  # 0.02 AIT > 0.01 fee
        lock["recipient"] = exchange_env["escrow"]
        exchange_env["transfers"].append(lock)
        exchange_env["post_responses"]["order_funded"] = (409, {"error": "lock under cover"})
        stats = await esm._scan_order_locks(cfg, head=1000)
        assert stats["refunds"] == 1
        owner_row = get_exchange_settlement("order_refund", esm._lock_refund_ref_id("0x0aa2"))
        assert owner_row is not None and owner_row["seller_address"] == SELLER_AIT
        assert monitor_mark("lock:0x0aa2")["outcome"] == "refunding"

    @pytest.mark.asyncio
    async def test_just_above_fee_stranger_lock_gets_row(self, exchange_env):
        """A stranger above the fee still gets the -order_id refund row —
        the bound only removes sub-fee refunds, not the refund itself."""
        cfg = _cfg(exchange_env)
        stranger = "0x6666666666666666666666666666666666666666"
        oid = _insert_order(
            exchange_env,
            funded_state="funded",
            backing_tx_hash="0xfirst",
            locked_ticks=1_000_000_000,
        )
        lock = _lock_tx(oid, "0xstray9", stranger, 720_000)
        lock["recipient"] = exchange_env["escrow"]
        exchange_env["transfers"].append(lock)
        stats = await esm._scan_order_locks(cfg, head=1000)
        assert stats["refunds"] == 1
        row = get_exchange_settlement("order_refund", -oid)
        assert row is not None and row["seller_address"] == stranger
        assert monitor_mark("lock:0xstray9")["outcome"] == "refunding"

    @pytest.mark.asyncio
    async def test_below_fee_follows_sweep_fee_accessor(self, exchange_env, monkeypatch):
        """The inbound skip reads _sweep_fee_ait() — the same accessor as
        the remainder skip — so both bounds move together if the fee
        source ever changes. The below-fee mark is terminal (CLEAN-1), so
        the post-change refund uses a second lock."""
        cfg = _cfg(exchange_env)
        stranger = "0x6666666666666666666666666666666666666666"
        oid = _insert_order(
            exchange_env,
            funded_state="funded",
            backing_tx_hash="0xfirst",
            locked_ticks=1_000_000_000,
        )
        lock = _lock_tx(oid, "0xdust3", stranger, 72_000_000)  # 2 AIT
        lock["recipient"] = exchange_env["escrow"]
        exchange_env["transfers"].append(lock)
        monkeypatch.setattr(esm, "_sweep_fee_ait", lambda: Decimal("5"))
        stats = await esm._scan_order_locks(cfg, head=1000)
        assert stats["refunds"] == 0
        assert monitor_mark("lock:0xdust3")["outcome"] == "below_fee"
        # A marked lock stays terminal even when the fee drops again.
        monkeypatch.setattr(esm, "_sweep_fee_ait", lambda: Decimal("0.01"))
        stats = await esm._scan_order_locks(cfg, head=1000)
        assert stats["refunds"] == 0
        # ...but the accessor still bounds every newly scanned lock.
        lock2 = _lock_tx(oid, "0xdust4", stranger, 72_000_000)
        lock2["recipient"] = exchange_env["escrow"]
        exchange_env["transfers"].append(lock2)
        stats = await esm._scan_order_locks(cfg, head=1000)
        assert stats["refunds"] == 1
        assert get_exchange_settlement("order_refund", -oid) is not None

    @pytest.mark.asyncio
    @pytest.mark.parametrize("bad_hash", ["", "0xZZZZ", None])
    async def test_bad_tx_hash_fallback_returns_duplicate(self, exchange_env, bad_hash, caplog):
        """Empty/non-hex/None input on the owner-fallback attempt fails
        closed to 'duplicate' (CLEAN-1): writes no row, logs ERROR naming
        the hash problem — never a ref_id collision."""
        cfg = _cfg(exchange_env)
        oid = _insert_order(exchange_env, order_type="SELL", funded_state="unfunded")
        insert_exchange_settlement(
            "order_refund",
            -oid,
            seller_address="0x6666666666666666666666666666666666666666",
            amount_ait=Decimal("1"),
            fee_ait=Decimal(0),
        )
        with caplog.at_level(logging.ERROR):
            outcome = await esm._ensure_order_refund(
                cfg, oid, SELLER_AIT, Decimal("1"), bad_hash, remainder=False, owner_lock=True
            )
        assert outcome == "duplicate"
        assert any("empty or not hex" in r.getMessage() for r in caplog.records)
        conn = bridge_db._connect_db()
        assert conn.execute("SELECT COUNT(*) FROM exchange_settlements").fetchone()[0] == 1
        conn.close()

    @pytest.mark.asyncio
    async def test_bad_tx_hash_marks_like_duplicate(self, exchange_env):
        """Through the scan, a bad tx hash marks the lock exactly like a
        duplicate — terminal, no retry, no row (CLEAN-1)."""
        cfg = _cfg(exchange_env)
        oid = _insert_order(exchange_env, order_type="SELL", funded_state="unfunded")
        insert_exchange_settlement(
            "order_refund",
            -oid,
            seller_address="0x6666666666666666666666666666666666666666",
            amount_ait=Decimal("1"),
            fee_ait=Decimal(0),
        )
        lock = _lock_tx(oid, "0xzzzz", SELLER_AIT, 72_000_000)
        lock["recipient"] = exchange_env["escrow"]
        exchange_env["transfers"].append(lock)
        exchange_env["post_responses"]["order_funded"] = (409, {"error": "lock under cover"})
        stats = await esm._scan_order_locks(cfg, head=1000)
        assert stats["refunds"] == 0
        assert monitor_mark("lock:0xzzzz")["outcome"] == "duplicate"

    @pytest.mark.asyncio
    async def test_below_fee_logs_warning_once_and_marks(self, exchange_env, caplog):
        """CLEAN-1: a sub-fee lock logs one WARNING naming the order id and
        lock hash, then marks terminal — re-scans log nothing and write
        no row."""
        cfg = _cfg(exchange_env)
        stranger = "0x6666666666666666666666666666666666666666"
        oid = _insert_order(
            exchange_env,
            funded_state="funded",
            backing_tx_hash="0xfirst",
            locked_ticks=1_000_000_000,
        )
        dust = _lock_tx(oid, "0xdust9", stranger, 36_000)
        dust["recipient"] = exchange_env["escrow"]
        exchange_env["transfers"].append(dust)
        with caplog.at_level(logging.WARNING):
            await esm._scan_order_locks(cfg, head=1000)
        warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
        assert len(warnings) == 1
        msg = warnings[0].getMessage()
        assert str(oid) in msg and "0xdust9" in msg and "sweep fee" in msg
        caplog.clear()
        await esm._scan_order_locks(cfg, head=1000)
        assert not [r for r in caplog.records if r.levelno >= logging.WARNING]

    @pytest.mark.asyncio
    async def test_failed_outer_mark_write_still_commits_row_and_mark(self, exchange_env, monkeypatch):
        """#3364: the order_refund row and its ``lock:<hash>`` mark commit in
        ONE transaction — when the scan's separate mark write fails after
        the outcome, both are already durable, so the rescan sees the mark
        and never re-enters the refund path."""
        cfg = _cfg(exchange_env)
        oid = _insert_order(exchange_env, order_type="SELL", funded_state="unfunded")
        lock = _lock_tx(oid, "0xatomic1", SELLER_AIT, 72_000_000)
        lock["recipient"] = exchange_env["escrow"]
        exchange_env["transfers"].append(lock)
        exchange_env["post_responses"]["order_funded"] = (409, {"error": "lock under cover"})

        real_mark = esm.insert_monitor_mark
        calls = {"n": 0}

        def _flaky_mark(*args: Any, **kwargs: Any):
            calls["n"] += 1
            if calls["n"] == 1:
                raise RuntimeError("simulated mark-write failure")
            return real_mark(*args, **kwargs)

        monkeypatch.setattr(esm, "insert_monitor_mark", _flaky_mark)
        # Main's scan contains a failed outer mark write (logs and moves
        # on — the row containment except added with the scan cursor) —
        # the point stands either way: row AND mark already committed
        # inside the settlement transaction before this write ran.
        await esm._scan_order_locks(cfg, head=1000)
        # Row AND mark both committed with the settlement insert.
        assert get_exchange_settlement("order_refund", -oid) is not None
        assert monitor_mark("lock:0xatomic1")["outcome"] == "refunding"
        # Rescan: the mark short-circuits before any outcome work.
        stats = await esm._scan_order_locks(cfg, head=1000)
        assert stats["refunds"] == 0
        conn = bridge_db._connect_db()
        assert conn.execute("SELECT COUNT(*) FROM exchange_settlements").fetchone()[0] == 1
        conn.close()

    @pytest.mark.asyncio
    async def test_markless_refund_row_dedupes_rescan_on_normalized_hash(self, exchange_env):
        """#3364: a pre-fix order_refund row whose mark write failed (row
        durable, mark absent) must NOT let the rescan take the owner
        lock-keyed fallback for a SECOND refund of the same lock — the
        normalized lock_tx_hash lookup dedupes first, whatever ref_id slot
        the surviving row took and whatever spelling it stored."""
        cfg = _cfg(exchange_env)
        oid = _insert_order(exchange_env, order_type="SELL", funded_state="unfunded")
        # Hold -order_id so an un-deduped rescan would take the fallback.
        insert_exchange_settlement(
            "order_refund",
            -oid,
            seller_address="0x6666666666666666666666666666666666666666",
            amount_ait=Decimal("1"),
            fee_ait=Decimal(0),
        )
        # The surviving refund row: lock-keyed ref_id, MIXED-CASE hash —
        # the wire spelling the RPC used when it first committed.
        survivor_ref = esm._lock_refund_ref_id("0x0bb2")
        assert survivor_ref is not None and survivor_ref < -(1 << 59)
        insert_exchange_settlement(
            "order_refund",
            survivor_ref,
            seller_address=SELLER_AIT,
            amount_ait=Decimal("2"),
            fee_ait=Decimal(0),
            lock_tx_hash="0x0BB2",
        )
        # Rescan observes the same lock lowercase — mark absent (the
        # pre-fix failure window), hash spelling differs.
        lock = _lock_tx(oid, "0x0bb2", SELLER_AIT, 72_000_000)
        lock["recipient"] = exchange_env["escrow"]
        exchange_env["transfers"].append(lock)
        exchange_env["post_responses"]["order_funded"] = (409, {"error": "lock under cover"})
        stats = await esm._scan_order_locks(cfg, head=1000)
        assert stats["refunds"] == 0
        conn = bridge_db._connect_db()
        rows = conn.execute("SELECT ref_id FROM exchange_settlements WHERE kind = 'order_refund' ORDER BY ref_id").fetchall()
        conn.close()
        # Only the two pre-existing rows — no second refund for 0x0bb2.
        assert [r[0] for r in rows] == sorted([-oid, survivor_ref])
        # The rescan still marks the lock terminal so it is not re-evaluated.
        assert monitor_mark("lock:0x0bb2")["outcome"] == "duplicate"


# ---------------------------------------------------------------------------
# #3374 — stranded-park atomicity + strict refund recipient
# ---------------------------------------------------------------------------


class TestStrandedParkAtomicity:
    @pytest.mark.asyncio
    async def test_parked_row_is_born_needs_review_sweep(self, exchange_env):
        """#3374: the parked row must exist ONLY at needs_review_sweep — the
        old two-commit version left a 'locked' window the same poll's drain
        could auto-refund."""
        tx_hash = "0x" + "ab" * 32
        esm._park_stranded_lock_refund(7, "0x" + "66" * 20, Decimal("1.5"), tx_hash, "test park")
        row = get_exchange_settlement("order_refund", esm._lock_refund_ref_id(tx_hash))
        assert row is not None
        assert row["status"] == "needs_review_sweep"
        assert "operator refund needed" in (row["error"] or "")

    @pytest.mark.asyncio
    async def test_parked_row_is_terminal_for_the_drain(self, exchange_env):
        """#3374: _process_settlement returns immediately on
        needs_review_sweep — no escrow outflow is ever signed for a parked
        row, even when its sender_address is empty."""
        cfg = _cfg(exchange_env)
        tx_hash = "0x" + "cd" * 32
        esm._park_stranded_lock_refund(7, "", Decimal("1.5"), tx_hash, "no sender")
        row = get_exchange_settlement("order_refund", esm._lock_refund_ref_id(tx_hash))
        assert row["seller_address"] is None
        await esm._process_settlement(cfg, row)
        assert exchange_env["ait_sends"] == []
        assert get_exchange_settlement("order_refund", row["ref_id"])["status"] == "needs_review_sweep"

    @pytest.mark.asyncio
    async def test_refund_with_unparseable_recipient_refuses_to_sign(self, exchange_env):
        """#3374: str(None)→'none' used to reach _sign_escrow_transfer — a
        sender-less lock got an escrow transfer signed to 'none'. The
        strict parse refuses and parks the row for the operator instead."""
        cfg = _cfg(exchange_env)
        oid = _insert_order(exchange_env, order_type="SELL", funded_state="unfunded")
        insert_exchange_settlement(
            "order_refund",
            -oid,
            seller_address=None,
            amount_ait=Decimal("1"),
            fee_ait=Decimal(0),
            lock_tx_hash="0x" + "00" * 32,
        )
        row = get_exchange_settlement("order_refund", -oid)
        await esm._process_settlement(cfg, row)
        fresh = get_exchange_settlement("order_refund", -oid)
        assert fresh["status"] == "needs_review_sweep"
        assert "recipient" in (fresh["error"] or "")
        assert exchange_env["ait_sends"] == []


# ---------------------------------------------------------------------------
# Lane 2 — prepay deposit scan
# ---------------------------------------------------------------------------


class TestPrepayScan:
    @pytest.mark.asyncio
    async def test_exchange_prepay_posts_credit(self, exchange_env):
        cfg = _cfg(exchange_env)
        insert_exchange_prepay_deposit("0xdep1", "0xfrom", Decimal("0.01"), SELLER_AIT.lower())
        stats = await esm._scan_prepay_credits(cfg, head=1000)
        assert stats["credited"] == 1
        post = exchange_env["posts"][-1]
        assert post["event"] == "prepaid_credit" and post["eth_tx_hash"] == "0xdep1"
        # The raw tag text goes to the endpoint as-typed — it canonicalizes.
        assert post["node_address"] == SELLER_AIT.lower()
        assert monitor_mark("credit:0xdep1")["outcome"] == "credited"

    @pytest.mark.asyncio
    async def test_poll_head_stamped_on_credit_event(self, exchange_env):
        """#3047: the poll's already-fetched chain head rides the
        prepaid_credit event — the exchange fails closed without one, so
        carrying ours keeps credits flowing through a node-side RPC blip."""
        cfg = _cfg(exchange_env)
        insert_exchange_prepay_deposit("0xdepH", "0xfrom", Decimal("0.01"), SELLER_AIT)
        stats = await esm._scan_prepay_credits(cfg, head=4242)
        assert stats["credited"] == 1
        assert exchange_env["posts"][-1]["head"] == 4242

    @pytest.mark.asyncio
    async def test_no_head_omits_stamp_but_still_posts(self, exchange_env):
        """#3047: a blind monitor still posts — the endpoint falls back to
        its own /rpc/head probe and only 503s (unmarked, retried) when
        BOTH sides lack a head."""
        cfg = _cfg(exchange_env)
        insert_exchange_prepay_deposit("0xdepN", "0xfrom", Decimal("0.01"), SELLER_AIT)
        stats = await esm._scan_prepay_credits(cfg, head=None)
        assert stats["credited"] == 1
        assert "head" not in exchange_env["posts"][-1]

    @pytest.mark.asyncio
    async def test_409_marks_unattributable_once(self, exchange_env):
        cfg = _cfg(exchange_env)
        exchange_env["post_responses"]["prepaid_credit"] = (409, {"error": "node not registered"})
        insert_exchange_prepay_deposit("0xdep2", "0xfrom", Decimal("0.01"), SELLER_AIT)
        stats = await esm._scan_prepay_credits(cfg, head=1000)
        assert stats["unattributable"] == 1
        # A second poll does not repost.
        stats = await esm._scan_prepay_credits(cfg, head=1000)
        assert stats["unattributable"] == 0
        assert len([p for p in exchange_env["posts"] if p["event"] == "prepaid_credit"]) == 1

    @pytest.mark.asyncio
    @pytest.mark.parametrize("node_status", ["seeded", "suspended"])
    async def test_409_ineligible_node_retries_until_registered(self, exchange_env, node_status):
        """#3369: the endpoint 409s for EVERY non-'registered' node — a
        seeded/suspended node is temporarily ineligible, not unattributable.
        No terminal mark: the deposit retries each poll and credits once the
        node registers."""
        from aitbc.crypto.signature_recovery import canonical_address

        cfg = _cfg(exchange_env)
        exchange_env["post_responses"]["prepaid_credit"] = (409, {"error": "node not registered"})
        node = canonical_address(SELLER_AIT, strict=True)
        conn = _exdb(exchange_env)
        conn.execute(
            "INSERT INTO node_registry (address, label, status) VALUES (?, ?, ?)",
            (node, "node-under-test", node_status),
        )
        conn.commit()
        conn.close()
        insert_exchange_prepay_deposit("0xdepI", "0xfrom", Decimal("0.01"), SELLER_AIT)

        stats = await esm._scan_prepay_credits(cfg, head=1000)
        assert stats["ineligible"] == 1 and stats["unattributable"] == 0
        assert monitor_mark("credit:0xdepI") is None
        # Still unmarked on the next poll — the endpoint keeps refusing.
        stats = await esm._scan_prepay_credits(cfg, head=1000)
        assert stats["ineligible"] == 1
        assert len([p for p in exchange_env["posts"] if p["event"] == "prepaid_credit"]) == 2

        # The node registers — the same deposit credits on the next poll.
        conn = _exdb(exchange_env)
        conn.execute("UPDATE node_registry SET status = 'registered' WHERE address = ?", (node,))
        conn.commit()
        conn.close()
        exchange_env["post_responses"].pop("prepaid_credit")
        stats = await esm._scan_prepay_credits(cfg, head=1000)
        assert stats["credited"] == 1
        assert monitor_mark("credit:0xdepI")["outcome"] == "credited"

    @pytest.mark.asyncio
    async def test_409_registered_race_still_retries(self, exchange_env):
        """#3369: the registry read happens after the endpoint's — a node
        that registered in between reads 'registered' here, which must
        retry (never terminal-mark) so the next poll credits it."""
        from aitbc.crypto.signature_recovery import canonical_address

        cfg = _cfg(exchange_env)
        exchange_env["post_responses"]["prepaid_credit"] = (409, {"error": "node not registered"})
        node = canonical_address(SELLER_AIT, strict=True)
        conn = _exdb(exchange_env)
        conn.execute(
            "INSERT INTO node_registry (address, label, status) VALUES (?, ?, 'registered')",
            (node, "node-raced"),
        )
        conn.commit()
        conn.close()
        insert_exchange_prepay_deposit("0xdepR", "0xfrom", Decimal("0.01"), SELLER_AIT)

        stats = await esm._scan_prepay_credits(cfg, head=1000)
        assert stats["ineligible"] == 1 and stats["unattributable"] == 0
        assert monitor_mark("credit:0xdepR") is None

    @pytest.mark.asyncio
    async def test_400_marked_rejected_not_retried(self, exchange_env):
        cfg = _cfg(exchange_env)
        exchange_env["post_responses"]["prepaid_credit"] = (400, {"error": "bad address"})
        insert_exchange_prepay_deposit("0xdep3", "0xfrom", Decimal("0.01"), "not-an-address")
        stats = await esm._scan_prepay_credits(cfg, head=1000)
        assert stats["rejected"] == 1
        stats = await esm._scan_prepay_credits(cfg, head=1000)
        assert stats["rejected"] == 0

    @pytest.mark.asyncio
    async def test_transport_failure_retries_next_poll(self, exchange_env):
        cfg = _cfg(exchange_env)
        insert_exchange_prepay_deposit("0xdep4", "0xfrom", Decimal("0.01"), SELLER_AIT)

        async def _boom(cfg, payload):
            raise RuntimeError("connection refused")

        with patch("wallet_app.bridge.exchange_settlement_monitor._post_event", _boom):
            stats = await esm._scan_prepay_credits(cfg, head=1000)
            assert stats["credited"] == 0
        # Unmarked — next poll posts again.
        stats = await esm._scan_prepay_credits(cfg, head=1000)
        assert stats["credited"] == 1

    @pytest.mark.asyncio
    async def test_normal_deposits_are_untouched(self, exchange_env):
        """Only 'exchange_prepay' rows feed the lane — a plain 'pending'
        deposit (the payout path's) must never be read here."""
        cfg = _cfg(exchange_env)
        bridge_db.insert_deposit("0xplain", "0xfrom", Decimal("0.5"), Decimal("100"), recipient=BUYER_AIT)
        stats = await esm._scan_prepay_credits(cfg, head=1000)
        assert stats["scanned"] == 0
        assert exchange_env["posts"] == []


# ---------------------------------------------------------------------------
# Lane 3 — backing expiry / stranded debit / lock remainder
# ---------------------------------------------------------------------------


class TestBackingScan:
    @pytest.mark.asyncio
    async def test_expired_open_order_posts_backing_expired(self, exchange_env):
        cfg = _cfg(exchange_env)
        oid = _insert_order(exchange_env, funded_state="funded", expiry_height=999)
        await esm._scan_backing(cfg, head=1000)
        assert exchange_env["posts"][-1] == {"event": "order_backing_expired", "order_id": oid, "head": 1000}

    @pytest.mark.asyncio
    async def test_unexpired_order_is_quiet(self, exchange_env):
        cfg = _cfg(exchange_env)
        _insert_order(exchange_env, funded_state="funded", expiry_height=5000)
        await esm._scan_backing(cfg, head=1000)
        assert [p for p in exchange_env["posts"] if p["event"] == "order_backing_expired"] == []

    @pytest.mark.asyncio
    async def test_stranded_buy_debit_posts_refund(self, exchange_env):
        cfg = _cfg(exchange_env)
        oid = _insert_order(exchange_env, order_type="BUY", status="cancelled", funded_state="funded")
        conn = _exdb(exchange_env)
        conn.execute(
            "INSERT INTO prepaid_debits (node_address, order_id, amount_eth, committed_eth, state) "
            "VALUES (?, ?, ?, '0', 'open')",
            (BUYER_AIT, oid, "0.01"),
        )
        conn.commit()
        conn.close()
        await esm._scan_backing(cfg, head=1000)
        assert {"event": "debit_refund", "order_id": oid} in exchange_env["posts"]

    @pytest.mark.asyncio
    async def test_expired_funded_sell_refunds_lock_remainder(self, exchange_env):
        cfg = _cfg(exchange_env)
        oid = _insert_order(
            exchange_env,
            status="expired",
            funded_state="backing_expired",
            backing_tx_hash="0xback",
            locked_ticks=1_500_000_000,  # 15 AIT locked
        )
        # One 10-AIT trade drew amount+fee=10.05 from the lock.
        _insert_trade(
            exchange_env,
            amount="10",
            fee_ait="0.05",
            sell_order_id=oid,
            settlement_state="settled",
        )
        sender = "0x6666666666666666666666666666666666666666"
        back = {
            "tx_hash": "0xback",
            "sender": sender,
            "recipient": exchange_env["escrow"],
            "value": 540_000_000,
            "block_height": 500,
            "status": "confirmed",
            "payload": {"sell_quote": oid},
        }
        exchange_env["transfers"].append(back)
        stats = await esm._scan_backing(cfg, head=1000)
        assert stats["refunds"] == 1
        row = get_exchange_settlement("order_refund", oid)
        # Remainder = 15 − 10.05 = 4.95 AIT back to the lock sender.
        assert row is not None
        assert Decimal(str(row["amount_ait"])) == Decimal("4.95")
        assert row["seller_address"] == sender

    @pytest.mark.asyncio
    async def test_remainder_refund_waits_for_live_settlements(self, exchange_env):
        cfg = _cfg(exchange_env)
        oid = _insert_order(
            exchange_env,
            status="expired",
            funded_state="backing_expired",
            backing_tx_hash="0xback",
            locked_ticks=1_500_000_000,
        )
        _insert_trade(exchange_env, amount="10", fee_ait="0.05", sell_order_id=oid, settlement_state="releasing")
        stats = await esm._scan_backing(cfg, head=1000)
        assert stats["refunds"] == 0
        assert get_exchange_settlement("order_refund", oid) is None

    @pytest.mark.asyncio
    async def test_stray_lock_never_blocks_owner_remainder_refund(self, exchange_env):
        """ETH-JOIN gap 2: a stranger's dust lock refunds under ref_id −oid,
        so it cannot squat the owner's +oid lock-remainder refund row."""
        cfg = _cfg(exchange_env)
        stranger = "0x6666666666666666666666666666666666666666"
        oid = _insert_order(exchange_env, order_type="SELL", funded_state="unfunded")
        stray = _lock_tx(oid, "0xstray", stranger, 36_000_000)
        stray["recipient"] = exchange_env["escrow"]
        exchange_env["transfers"].append(stray)
        stats = await esm._scan_order_locks(cfg, head=1000)
        assert stats["refunds"] == 1
        assert get_exchange_settlement("order_refund", -oid) is not None
        assert get_exchange_settlement("order_refund", oid) is None
        # The owner then funds, fills once (10 AIT + 0.05 fee), and the order
        # is cancelled — 15 − 10.05 = 4.95 AIT of backing is stranded.
        conn = _exdb(exchange_env)
        conn.execute(
            "UPDATE orders SET status = 'cancelled', funded_state = 'funded', "
            "backing_tx_hash = '0xback', locked_ticks = 1500000000 WHERE id = ?",
            (oid,),
        )
        conn.commit()
        conn.close()
        _insert_trade(exchange_env, amount="10", fee_ait="0.05", sell_order_id=oid, settlement_state="settled")
        exchange_env["transfers"].append(
            {
                "tx_hash": "0xback",
                "sender": SELLER_AIT,
                "recipient": exchange_env["escrow"],
                "value": 540_000_000,
                "block_height": 500,
                "status": "confirmed",
                "payload": {"sell_quote": oid},
            }
        )
        stats = await esm._scan_backing(cfg, head=1000)
        assert stats["refunds"] == 1
        row = get_exchange_settlement("order_refund", oid)
        assert row is not None
        assert row["seller_address"] == SELLER_AIT
        assert Decimal(str(row["amount_ait"])) == Decimal("4.95")

    @pytest.mark.asyncio
    async def test_second_stray_lock_logs_duplicate_not_second_refund(self, exchange_env, caplog):
        """The UNIQUE pair still bounds inbound refunds to one per order — a
        second stray is logged for the operator and never a second row."""
        cfg = _cfg(exchange_env)
        stranger = "0x6666666666666666666666666666666666666666"
        oid = _insert_order(exchange_env, order_type="SELL", funded_state="unfunded")
        for tx_hash in ("0xstray1", "0xstray2"):
            lock = _lock_tx(oid, tx_hash, stranger, 36_000_000)
            lock["recipient"] = exchange_env["escrow"]
            exchange_env["transfers"].append(lock)
        with caplog.at_level(logging.ERROR):
            stats = await esm._scan_order_locks(cfg, head=1000)
        assert stats["refunds"] == 1
        assert monitor_mark("lock:0xstray1")["outcome"] == "refunding"
        assert monitor_mark("lock:0xstray2")["outcome"] == "duplicate"
        assert any("second stray lock" in r.getMessage() for r in caplog.records)
        assert get_exchange_settlement("order_refund", -oid) is not None
        assert get_exchange_settlement("order_refund", oid) is None

    @pytest.mark.asyncio
    async def test_lock_sender_normalizes_hash_spelling(self, exchange_env):
        """Gap 4: _lock_sender must find the recorded lock when the RPC
        respells its hash — otherwise the remainder refund falls back to
        the order owner and pays the wrong account."""
        cfg = _cfg(exchange_env)
        stranger = "0x6666666666666666666666666666666666666666"
        oid = _insert_order(
            exchange_env,
            status="cancelled",
            funded_state="funded",
            backing_tx_hash="0xABCDEF00",  # order row respelled vs the chain row
            locked_ticks=1_000_000_000,
        )
        exchange_env["transfers"].append(
            {
                "tx_hash": "0xabcdef00",
                "sender": stranger,
                "recipient": exchange_env["escrow"],
                "value": 360_000_000,
                "block_height": 500,
                "status": "confirmed",
                "payload": {"sell_quote": oid},
            }
        )
        stats = await esm._scan_backing(cfg, head=1000)
        assert stats["refunds"] == 1
        row = get_exchange_settlement("order_refund", oid)
        assert row is not None and row["seller_address"] == stranger  # not the order owner


# ---------------------------------------------------------------------------
# #3367 — committed-but-unsettled buyer ETH reserve term
# ---------------------------------------------------------------------------


class TestCommittedUnsettledEth:
    def test_non_terminal_states_sum_terminal_do_not(self, exchange_env):
        """Every settlement_state whose commitment is still held owes buyer
        ETH — locked, in-flight, and the refund lane. 'failed' is terminal
        like 'refunded' post-#3366 (the mirror releases committed_eth).
        NULL-state trades never entered the settlement machine and owe
        nothing here."""
        _insert_trade(exchange_env, total="0.10", settlement_state="locked")
        _insert_trade(exchange_env, total="0.20", settlement_state="released")
        _insert_trade(exchange_env, total="0.30", settlement_state="refunding")
        _insert_trade(exchange_env, total="0.40", settlement_state="refund_pending")
        _insert_trade(exchange_env, total="0.50", settlement_state="failed")
        _insert_trade(exchange_env, total="0.60", settlement_state="settled")
        _insert_trade(exchange_env, total="0.70", settlement_state="refunded")
        _insert_trade(exchange_env, total="0.80", settlement_state=None)
        assert esm.exchange_committed_unsettled_eth() == Decimal("1.00")

    def test_unlinked_trade_still_reserves(self, exchange_env):
        """A trade with NULL order links can never get a settlement row
        (_ensure_trade_rows marks it terminal) — the mirror sum is the
        only thing holding its buyer ETH."""
        _insert_trade(exchange_env, total="0.25", settlement_state="locked", buy_order_id=None, sell_order_id=None)
        assert esm.exchange_committed_unsettled_eth() == Decimal("0.25")

    def test_reserve_covered_trade_is_not_double_counted(self, exchange_env):
        """A trade whose settlement row sits in a reserve status is
        already counted by get_exchange_pending_eth_reserve — the
        committed sum must skip it or the same ETH reserves twice."""
        covered_tid = _insert_trade(exchange_env, total="0.10", settlement_state="locked")
        _insert_trade(exchange_env, total="0.20", settlement_state="refunding")
        sid = insert_exchange_settlement(
            "trade",
            covered_tid,
            amount_ait=Decimal("10"),
            eth_amount=Decimal("0.10"),
            fee_ait=Decimal("0.05"),
        )
        assert sid is not None
        # Row sits in 'locked' — a reserve status — so the trade is covered.
        assert esm.exchange_committed_unsettled_eth() == Decimal("0.20")
        # A refund-lane settlement row is NOT a reserve status: the row
        # term misses it, so the mirror must count the trade.
        refund_tid = _insert_trade(exchange_env, total="0.30", settlement_state="refunding")
        sid2 = insert_exchange_settlement(
            "trade",
            refund_tid,
            amount_ait=Decimal("10"),
            eth_amount=Decimal("0.30"),
            fee_ait=Decimal("0.05"),
        )
        assert sid2 is not None
        update_exchange_settlement(sid2, "refunding")
        assert esm.exchange_committed_unsettled_eth() == Decimal("0.50")

    def test_exclude_trade_id_skips_the_payout_trade(self, exchange_env):
        """A release pass discounts the trade it is about to pay — the
        mirror sum must not reserve against itself (#2894 analogue)."""
        tid = _insert_trade(exchange_env, total="0.10", settlement_state="locked")
        _insert_trade(exchange_env, total="0.20", settlement_state="locked")
        assert esm.exchange_committed_unsettled_eth(exclude_trade_id=tid) == Decimal("0.20")

    def test_missing_database_is_zero(self, tmp_path, monkeypatch):
        monkeypatch.setenv("EXCHANGE_DATABASE_URL", f"sqlite:///{tmp_path}/absent/exchange.db")
        assert esm.exchange_committed_unsettled_eth() == Decimal("0")

    def test_exchange_db_without_trades_table_fails_closed(self, tmp_path, monkeypatch):
        """Same #3072 contract as the prepaid term: an exchange.db that
        exists but lacks the trades table is a schema mismatch — the
        error propagates so _pending_eth_reserve fails the lanes closed."""
        db = tmp_path / "exchange.db"
        conn = sqlite3.connect(db)
        conn.execute("CREATE TABLE unrelated (id INTEGER)")
        conn.commit()
        conn.close()
        monkeypatch.setenv("EXCHANGE_DATABASE_URL", f"sqlite:///{db}")
        with pytest.raises(sqlite3.Error):
            esm.exchange_committed_unsettled_eth()


# ---------------------------------------------------------------------------
# Trade-row ensure + mirror
# ---------------------------------------------------------------------------


class TestTradeRows:
    def test_ensure_creates_denormalized_row(self, exchange_env):
        cfg = _cfg(exchange_env)
        buy_id = _insert_order(exchange_env, order_type="BUY", user_address=BUYER_AIT)
        sell_id = _insert_order(exchange_env, seller_eth_address=SELLER_ETH)
        tid = _insert_trade(exchange_env, buy_order_id=buy_id, sell_order_id=sell_id)
        stats = esm._ensure_trade_rows(cfg)
        assert stats["created"] == 1
        row = get_exchange_settlement("trade", tid)
        assert row is not None and row["status"] == "locked"
        assert row["buyer_address"] == BUYER_AIT
        assert row["seller_eth_address"] == SELLER_ETH
        assert Decimal(str(row["eth_amount"])) == Decimal("0.01")
        assert Decimal(str(row["fee_ait"])) == Decimal("0.05")
        # Idempotent — a second pass creates nothing.
        assert esm._ensure_trade_rows(cfg)["created"] == 0

    def test_terminal_mirror_gets_no_row(self, exchange_env):
        cfg = _cfg(exchange_env)
        _insert_trade(exchange_env, settlement_state="settled", buy_order_id=1, sell_order_id=2)
        assert esm._ensure_trade_rows(cfg)["created"] == 0

    def test_unlinked_trade_marks_terminal_once(self, exchange_env, caplog):
        """Gap 6: a trade with NULL order links gets one ERROR and a terminal
        monitor mark — no settlement row, no ERROR on later polls."""
        cfg = _cfg(exchange_env)
        tid = _insert_trade(exchange_env, buy_order_id=None, sell_order_id=None)
        with caplog.at_level(logging.ERROR):
            stats = esm._ensure_trade_rows(cfg)
            stats2 = esm._ensure_trade_rows(cfg)
        assert stats["created"] == 0 and stats2["created"] == 0
        errs = [r for r in caplog.records if r.levelno >= logging.ERROR and str(tid) in r.getMessage()]
        assert len(errs) == 1
        mark = monitor_mark(f"unlinked-trade:{tid}")
        assert mark is not None and mark["outcome"] == "no_order_links"
        assert get_exchange_settlement("trade", tid) is None

    def test_no_payout_trade_skips_counts_and_self_heals(self, exchange_env, caplog):
        """Gap 5: no resolvable payout address skips the row without a mark —
        counted in the stats, ERROR rate-limited to once per hour, and the
        trade settles on its own once a payout address appears."""
        cfg = _cfg(exchange_env)
        buy_id = _insert_order(exchange_env, order_type="BUY", user_address=BUYER_AIT)
        sell_id = _insert_order(exchange_env, seller_eth_address=None)
        tid = _insert_trade(exchange_env, buy_order_id=buy_id, sell_order_id=sell_id)
        esm._no_payout_last_log.clear()
        with caplog.at_level(logging.DEBUG):
            stats = esm._ensure_trade_rows(cfg)
            stats2 = esm._ensure_trade_rows(cfg)
        assert stats["created"] == 0 and stats["no_payout_skipped"] == 1
        assert stats2["created"] == 0 and stats2["no_payout_skipped"] == 1
        assert get_exchange_settlement("trade", tid) is None
        errs = [r for r in caplog.records if r.levelno >= logging.ERROR]
        assert len(errs) == 1  # only the first poll logs ERROR
        assert any(r.levelno == logging.DEBUG for r in caplog.records)
        # A payout address appearing later heals it — next poll creates the row.
        conn = _exdb(exchange_env)
        conn.execute("UPDATE orders SET seller_eth_address = ? WHERE id = ?", (SELLER_ETH, sell_id))
        conn.commit()
        conn.close()
        stats3 = esm._ensure_trade_rows(cfg)
        assert stats3["created"] == 1 and stats3["no_payout_skipped"] == 0
        assert get_exchange_settlement("trade", tid)["seller_eth_address"] == SELLER_ETH

    @pytest.mark.asyncio
    async def test_poll_summary_counts_no_payout_skips(self, exchange_env):
        buy_id = _insert_order(exchange_env, order_type="BUY", user_address=BUYER_AIT)
        sell_id = _insert_order(exchange_env, seller_eth_address=None)
        _insert_trade(exchange_env, buy_order_id=buy_id, sell_order_id=sell_id)
        summary = await esm.poll_exchange_settlements_once()
        assert summary["no_payout_skipped"] == 1
        assert summary["new_rows"] == {"created": 0}

    @pytest.mark.asyncio
    async def test_mirror_replays_missed_states_after_restart(self, exchange_env):
        """Ledger at 'settling' while the mirror is still 'locked' — the
        pass must post the intermediate states in order (the endpoint's
        forward-only map refuses skips)."""
        cfg = _cfg(exchange_env)
        tid = _insert_trade(exchange_env, settlement_state="locked")
        sid = insert_exchange_settlement("trade", tid, amount_ait=Decimal("10"), eth_amount=Decimal("0.01"))
        update_exchange_settlement(sid, "settling", escrow_out_nonce=3, escrow_out_tx="{}")
        await esm._mirror_pass(cfg)
        states = [p["state"] for p in exchange_env["posts"] if p["event"] == "trade_state"]
        assert states == ["releasing", "released", "settling"]

    @pytest.mark.asyncio
    async def test_mirror_409_never_blocks_ledger(self, exchange_env):
        cfg = _cfg(exchange_env)
        tid = _insert_trade(exchange_env, settlement_state="locked")
        sid = insert_exchange_settlement("trade", tid)
        update_exchange_settlement(sid, "releasing")
        exchange_env["post_responses"]["trade_state"] = (409, {"error": "cannot move"})
        await esm._mirror_pass(cfg)  # must not raise
        assert get_exchange_settlement("trade", tid)["status"] == "releasing"

    @pytest.mark.asyncio
    async def test_mirror_posts_hashes_on_settled(self, exchange_env):
        cfg = _cfg(exchange_env)
        tid = _insert_trade(exchange_env, settlement_state="settling")
        sid = insert_exchange_settlement("trade", tid)
        update_exchange_settlement(
            sid,
            "settled",
            eth_tx_hash="0xeth",
            settle_ait_tx_hash="0xait",
            settle_fee_tx_hash="0xfee",
        )
        await esm._mirror_pass(cfg)
        post = [p for p in exchange_env["posts"] if p["event"] == "trade_state"][-1]
        assert post["state"] == "settled"
        assert post["eth_tx_hash"] == "0xeth" and post["ait_tx_hash"] == "0xait" and post["fee_tx_hash"] == "0xfee"

    @pytest.mark.asyncio
    async def test_set_status_mirror_posts_ait_hash_from_field(self, exchange_env):
        """The leg-1 seal site passes settle_ait_tx_hash as a field — the
        mirror must post the merged row, not the stale pre-update one (the
        D2 trade-7 gap)."""
        cfg = _cfg(exchange_env)
        tid = _insert_trade(exchange_env, settlement_state="settling")
        row = _trade_row(tid, status="settling")
        await esm._set_status_and_mirror(cfg, row, "settled", settle_ait_tx_hash="0xait1")
        post = [p for p in exchange_env["posts"] if p["event"] == "trade_state"][-1]
        assert post["state"] == "settled"
        assert post["ait_tx_hash"] == "0xait1"

    @pytest.mark.asyncio
    async def test_set_status_mirror_posts_fee_hash_from_field(self, exchange_env):
        """Leg-2 seal passes settle_fee_tx_hash as a field; the merged row
        also carries the already-persisted leg-1 hash."""
        cfg = _cfg(exchange_env)
        tid = _insert_trade(exchange_env, settlement_state="settling")
        row = _trade_row(tid, status="settling", settle_ait_tx_hash="0xait1")
        await esm._set_status_and_mirror(cfg, row, "settled", settle_fee_tx_hash="0xfee2")
        post = [p for p in exchange_env["posts"] if p["event"] == "trade_state"][-1]
        assert post["state"] == "settled"
        assert post["ait_tx_hash"] == "0xait1"
        assert post["fee_tx_hash"] == "0xfee2"

    @pytest.mark.asyncio
    async def test_set_status_mirror_failure_still_persists(self, exchange_env):
        """A mirror post that raises is logged, never raised — the ledger
        transition persists (best-effort mirror)."""
        cfg = _cfg(exchange_env)
        tid = _insert_trade(exchange_env, settlement_state="settling")
        row = _trade_row(tid, status="settling")

        async def _boom(_cfg, _payload):
            raise ConnectionError("exchange down")

        with patch("wallet_app.bridge.exchange_settlement_monitor._post_event", _boom):
            await esm._set_status_and_mirror(cfg, row, "settled", settle_ait_tx_hash="0xait1")
        fresh = get_exchange_settlement("trade", tid)
        assert fresh["status"] == "settled" and fresh["settle_ait_tx_hash"] == "0xait1"

    @pytest.mark.asyncio
    async def test_mirror_read_failure_never_raises(self, exchange_env, monkeypatch):
        """#3376: an exchange.db read error inside _mirror_trade_state is
        logged and swallowed — after a successful ETH broadcast it used to
        propagate into _resolve_release_failure and park a normal release
        as needs_review."""
        cfg = _cfg(exchange_env)
        tid = _insert_trade(exchange_env, settlement_state="locked")
        row = _trade_row(tid, status="releasing")

        def _boom(_cfg_arg: Any, _sql: str, _params: tuple = ()) -> None:
            raise sqlite3.OperationalError("database is locked")

        monkeypatch.setattr(esm, "_ro_one", _boom)
        # Must not raise; the ledger row is untouched by the failed mirror.
        await esm._mirror_trade_state(cfg, str(tid), "released", row)
        assert get_exchange_settlement("trade", tid)["status"] == "releasing"

    @pytest.mark.asyncio
    async def test_set_status_mirror_read_failure_still_persists(self, exchange_env, monkeypatch):
        """#3376 end-to-end: the ledger transition completes even when the
        mirror's exchange.db read faults — the mirror is best-effort."""
        cfg = _cfg(exchange_env)
        tid = _insert_trade(exchange_env, settlement_state="settling")
        row = _trade_row(tid, status="settling")

        def _boom(_cfg_arg: Any, _sql: str, _params: tuple = ()) -> None:
            raise sqlite3.OperationalError("database is locked")

        monkeypatch.setattr(esm, "_ro_one", _boom)
        persisted = await esm._set_status_and_mirror(cfg, row, "settled", settle_ait_tx_hash="0xait1")
        assert persisted is True
        fresh = get_exchange_settlement("trade", tid)
        assert fresh["status"] == "settled" and fresh["settle_ait_tx_hash"] == "0xait1"


# ---------------------------------------------------------------------------
# Trade driver — status handlers
# ---------------------------------------------------------------------------


class TestDriver:
    @pytest.mark.asyncio
    async def test_locked_releases_eth_intent_first(self, exchange_env):
        cfg = _cfg(exchange_env)
        row = _trade_row()
        await esm._handle_locked(cfg, row)
        fresh = get_exchange_settlement("trade", 1)
        # The intent (hash + nonce) persisted and the broadcast happened
        # (the stub recorded it).
        assert fresh["status"] == "releasing"
        assert fresh["eth_tx_hash"] and fresh["release_nonce"] == 7
        assert len(exchange_env["eth_sends"]) == 1
        assert fresh["id"] == row["id"]

    @pytest.mark.asyncio
    async def test_locked_parks_on_reserve_deficit(self, exchange_env):
        cfg = _cfg(exchange_env)
        exchange_env["eth_balance"] = Decimal("0.0001")
        row = _trade_row()
        await esm._handle_locked(cfg, row)
        fresh = get_exchange_settlement("trade", 1)
        assert fresh["status"] == "queued_reserve"
        assert exchange_env["eth_sends"] == []

    @pytest.mark.asyncio
    async def test_missing_payout_parks_needs_review(self, exchange_env):
        cfg = _cfg(exchange_env)
        row = _trade_row(seller_eth_address=None)
        await esm._handle_locked(cfg, row)
        assert get_exchange_settlement("trade", 1)["status"] == "needs_review"

    @pytest.mark.asyncio
    async def test_release_deadline_refunds_stuck_pre_release_row(self, exchange_env):
        """#3368: a 'locked' row older than EXCHANGE_SETTLEMENT_RELEASE_DEADLINE refunds
        instead of parking forever — over-cap, dead-reserve and reorged-lock
        rows all funnel here. The refund sweep runs the normal AIT leg."""
        cfg = _cfg(exchange_env)
        # #3373: the mirror replays only for trades present in exchange.db —
        # seed the exchange-side row (bridge ref "trade", 1 ⇒ tid 1).
        _insert_trade(exchange_env)
        row = _trade_row(status="queued_reserve", error="0.5 ETH exceeds EXCHANGE_SETTLEMENT_MAX_ETH_PER_TX=0.05")
        conn = bridge_db._connect_db()
        conn.execute(
            "UPDATE exchange_settlements SET created_at = ? WHERE id = ?",
            ("2020-01-01 00:00:00", row["id"]),
        )
        conn.commit()
        conn.close()

        await esm._handle_locked(cfg, get_exchange_settlement("trade", 1))

        fresh = get_exchange_settlement("trade", 1)
        assert fresh["status"] == "refunding"
        assert fresh["escrow_out_nonce"] == 0
        assert len(exchange_env["ait_sends"]) == 1
        assert exchange_env["eth_sends"] == []
        # The mirror saw the canonical refund-lane replay.
        states = [p["state"] for p in exchange_env["posts"] if p["event"] == "trade_state"]
        assert "refund_pending" in states

    @pytest.mark.asyncio
    async def test_release_deadline_leaves_fresh_rows_alone(self, exchange_env):
        """#3368: the deadline keys on row age — a fresh 'locked' row still
        takes the normal release path."""
        cfg = _cfg(exchange_env)
        _trade_row()
        await esm._handle_locked(cfg, get_exchange_settlement("trade", 1))
        assert get_exchange_settlement("trade", 1)["status"] == "releasing"
        assert len(exchange_env["eth_sends"]) == 1

    @pytest.mark.asyncio
    async def test_over_cap_park_logs_warning(self, exchange_env, monkeypatch, caplog):
        """#3368: the per-tx-cap park never self-recovers — it must not be
        silent until the release deadline."""
        monkeypatch.setenv("EXCHANGE_SETTLEMENT_MAX_ETH_PER_TX", "0.0005")
        cfg = _cfg(exchange_env)
        _trade_row()
        with caplog.at_level(logging.WARNING, logger="wallet_app.bridge.exchange_settlement_driver"):
            await esm._handle_locked(cfg, get_exchange_settlement("trade", 1))
        fresh = get_exchange_settlement("trade", 1)
        assert fresh["status"] == "queued_reserve"
        assert "MAX_ETH_PER_TX" in str(fresh["error"])
        assert any("exceeds EXCHANGE_SETTLEMENT_MAX_ETH_PER_TX" in r.message for r in caplog.records)
        assert exchange_env["eth_sends"] == []

    @pytest.mark.asyncio
    async def test_releasing_confirmed_receipt_releases(self, exchange_env):
        cfg = _cfg(exchange_env)
        exchange_env["receipts"]["0xeth1"] = {"status": "0x1", "blockNumber": "0x100"}
        exchange_env["nonces"]["latest"] = 8
        row = _trade_row(status="releasing", eth_tx_hash="0xeth1", release_nonce=7)
        await esm._handle_inflight(cfg, row)
        assert get_exchange_settlement("trade", 1)["status"] == "released"

    @pytest.mark.asyncio
    async def test_releasing_proven_unsent_refunds(self, exchange_env):
        cfg = _cfg(exchange_env)
        # Receipt says the recorded hash reverted — proven not sent.
        exchange_env["receipts"]["0xeth1"] = {"status": "0x0", "blockNumber": "0x100"}
        row = _trade_row(status="releasing", eth_tx_hash="0xeth1", release_nonce=7)
        await esm._handle_inflight(cfg, row)
        fresh = get_exchange_settlement("trade", 1)
        assert fresh["status"] == "refunding"
        assert fresh["escrow_out_nonce"] == 0  # the refund sweep's intent
        assert len(exchange_env["ait_sends"]) == 1
        # The refund leg: amount+fee back to the seller (AIT address).
        sent = exchange_env["ait_sends"][0]
        assert sent["payload"]["exs_ref"] == row["id"]

    @pytest.mark.asyncio
    async def test_young_pending_release_logs_warning_not_error(self, exchange_env, monkeypatch, caplog):
        """#3375 (ETH-18 port): a just-broadcast release still unverifiable
        on chain is a routine delay — WARNING, never ERROR."""
        import logging

        cfg = _cfg(exchange_env)
        tid = _insert_trade(exchange_env, settlement_state="locked")
        row = _trade_row(tid, status="releasing", eth_tx_hash="0xeth1", release_nonce=7)

        async def _unknown(_row: dict[str, Any]) -> tuple[str, str]:
            return ("unknown", "chain_view")

        monkeypatch.setattr(esd, "_verify_settlement_release_outcome", _unknown)
        with caplog.at_level(logging.WARNING, logger="wallet_app.bridge.exchange_settlement_monitor"):
            await esm._handle_inflight(cfg, row)
        assert get_exchange_settlement("trade", tid)["status"] == "needs_review"
        msgs = [(r.levelno, r.getMessage()) for r in caplog.records]
        assert any(lvl == logging.WARNING and "reason=chain_view" in m and "age=" in m for lvl, m in msgs)
        assert not any(lvl >= logging.ERROR for lvl, m in msgs)

    @pytest.mark.asyncio
    async def test_old_pending_release_still_logs_error(self, exchange_env, monkeypatch, caplog):
        """#3375: the same pending view past the grace window is genuinely
        unverifiable — stays ERROR with reason and age named."""
        import logging

        cfg = _cfg(exchange_env)
        tid = _insert_trade(exchange_env, settlement_state="locked")
        row = _trade_row(tid, status="releasing", eth_tx_hash="0xeth1", release_nonce=7)

        async def _unknown(_row: dict[str, Any]) -> tuple[str, str]:
            return ("unknown", "chain_view")

        monkeypatch.setattr(esd, "_verify_settlement_release_outcome", _unknown)
        monkeypatch.setattr(wdm, "_release_intent_age_seconds", lambda _r: 7000.0)
        with caplog.at_level(logging.WARNING, logger="wallet_app.bridge.exchange_settlement_monitor"):
            await esm._handle_inflight(cfg, row)
        msgs = [(r.levelno, r.getMessage()) for r in caplog.records]
        assert any(lvl >= logging.ERROR and "unverifiable" in m and "reason=chain_view" in m for lvl, m in msgs)

    @pytest.mark.asyncio
    async def test_released_starts_settle_leg1(self, exchange_env):
        cfg = _cfg(exchange_env)
        exchange_env["receipts"]["0xeth1"] = {"status": "0x1", "blockNumber": "0x100"}
        exchange_env["nonces"]["latest"] = 8
        row = _trade_row(status="released", eth_tx_hash="0xeth1", release_nonce=7)
        await esm._handle_released(cfg, row)
        fresh = get_exchange_settlement("trade", 1)
        assert fresh["status"] == "settling"
        assert fresh["escrow_out_nonce"] == 0 and fresh["escrow_out_tx"]
        # Leg 1 = amount → buyer, tagged exs_ref.
        sent = exchange_env["ait_sends"][0]
        assert sent["payload"]["exs_ref"] == row["id"]

    @pytest.mark.asyncio
    async def test_settling_leg1_seal_broadcasts_leg2(self, exchange_env):
        cfg = _cfg(exchange_env)
        row = _trade_row(status="settling", escrow_out_nonce=3, escrow_out_tx="{}")
        # The sealed leg-1 outflow: amount→buyer at escrow nonce 3.
        leg1 = {
            "tx_hash": "0xleg1",
            "sender": exchange_env["escrow"],
            "recipient": BUYER_AIT,
            "value": 360_000_000,  # 10 AIT in chain units
            "block_height": 610,
            "status": "confirmed",
            "nonce": 3,
            "payload": {"exs_ref": row["id"], "reason": "settling"},
        }
        exchange_env["transfers"].append(leg1)
        exchange_env["escrow_nonce"] = 4  # leg1 consumed nonce 3; next free is 4
        await esm._resolve_sweep(cfg, row)
        fresh = get_exchange_settlement("trade", 1)
        assert fresh["status"] == "settling"  # leg 2 now in flight
        assert fresh["settle_ait_tx_hash"] == "0xleg1"
        assert fresh["escrow_out_nonce"] == 4  # leg2's intent overwrote leg1's
        leg2 = exchange_env["ait_sends"][-1]
        assert leg2["payload"]["reason"] == "settle_fee"
        assert leg2["payload"]["exs_ref"] == row["id"]

    @pytest.mark.asyncio
    async def test_settling_leg2_seal_settles(self, exchange_env):
        cfg = _cfg(exchange_env)
        row = _trade_row(
            status="settling",
            settle_ait_tx_hash="0xleg1",
            escrow_out_nonce=4,
            escrow_out_tx="{}",
        )
        leg2 = {
            "tx_hash": "0xleg2",
            "sender": exchange_env["escrow"],
            "recipient": TEST_TREASURY,
            "value": 1_800_000,  # 0.05 AIT fee in chain units
            "block_height": 611,
            "status": "confirmed",
            "nonce": 4,
            "payload": {"exs_ref": row["id"], "reason": "settle_fee"},
        }
        exchange_env["transfers"].append(leg2)
        await esm._resolve_sweep(cfg, row)
        fresh = get_exchange_settlement("trade", 1)
        assert fresh["status"] == "settled"
        assert fresh["settle_fee_tx_hash"] == "0xleg2"

    @pytest.mark.asyncio
    async def test_foreign_nonce_consumption_parks_sweep(self, exchange_env):
        cfg = _cfg(exchange_env)
        # Account nonce (4) has passed the intent nonce (3) but no matching
        # outflow is on chain — a foreign tx consumed it: undecidable.
        exchange_env["escrow_nonce"] = 4
        row = _trade_row(status="refunding", escrow_out_nonce=3, escrow_out_tx="{}")
        await esm._resolve_sweep(cfg, row)
        assert get_exchange_settlement("trade", 1)["status"] == "needs_review_sweep"

    @pytest.mark.asyncio
    async def test_unsealed_intent_rebroadcasts_stored_blob(self, exchange_env):
        cfg = _cfg(exchange_env)
        blob = {"signed": "yes"}
        row = _trade_row(status="refunding", escrow_out_nonce=3, escrow_out_tx=json.dumps(blob))
        await esm._resolve_sweep(cfg, row)
        assert exchange_env["ait_sends"][-1] == blob
        assert get_exchange_settlement("trade", 1)["status"] == "refunding"

    @pytest.mark.asyncio
    async def test_rebroadcast_defers_while_other_sweep_inflight(self, exchange_env):
        """#3371: the resolver's re-broadcast re-enters serialization — a
        sell-lane sweep in flight defers it (no broadcast, budget
        untouched) instead of putting two escrow sweeps in flight."""
        from wallet_app.bridge.bridge_db import insert_sell_lock, update_sell_lock_status

        insert_sell_lock(
            ait_tx_hash="0xsellblk",
            shop_ait_address="0xsender",
            amount_ait=Decimal("1"),
            quote_id="sq_blk",
        )
        update_sell_lock_status("0xsellblk", "settling", escrow_out_nonce=1, escrow_out_tx="{}")
        cfg = _cfg(exchange_env)
        blob = {"signed": "yes"}
        row = _trade_row(status="refunding", escrow_out_nonce=3, escrow_out_tx=json.dumps(blob))
        await esm._resolve_sweep(cfg, row)
        assert exchange_env["ait_sends"] == []
        fresh = get_exchange_settlement("trade", 1)
        assert fresh["status"] == "refunding" and not fresh["sweep_rebroadcasts"]
        # Once the sell sweep resolves, the next poll re-broadcasts.
        update_sell_lock_status("0xsellblk", "refunded")
        await esm._resolve_sweep(cfg, row)
        assert exchange_env["ait_sends"][-1] == blob
        # #3355: the first post-deferral poll records the baseline height and
        # counts nothing — the budget burns on chain advancements the blob
        # fails to seal at, not on polls.
        assert get_exchange_settlement("trade", 1)["sweep_rebroadcasts"] == 0
        exchange_env["chain_height"] = 1001
        await esm._resolve_sweep(cfg, get_exchange_settlement("trade", 1))
        assert get_exchange_settlement("trade", 1)["sweep_rebroadcasts"] == 1

    @pytest.mark.asyncio
    async def test_needs_review_sweep_is_parked(self, exchange_env):
        cfg = _cfg(exchange_env)
        row = _trade_row(status="needs_review_sweep")
        await esm._process_settlement(cfg, row)
        assert exchange_env["posts"] == [] and exchange_env["ait_sends"] == []

    @pytest.mark.asyncio
    async def test_inflight_sweep_serializes_lanes(self, exchange_env):
        """A sell-lane sweep in flight defers a released settle leg."""
        from wallet_app.bridge.bridge_db import insert_sell_lock, update_sell_lock_status

        sid = insert_sell_lock(
            ait_tx_hash="0xsell",
            shop_ait_address="0xsender",
            amount_ait=Decimal("1"),
            quote_id="sellq_x",
        )
        assert sid
        update_sell_lock_status("0xsell", "settling", escrow_out_nonce=1, escrow_out_tx="{}")
        cfg = _cfg(exchange_env)
        exchange_env["receipts"]["0xeth1"] = {"status": "0x1", "blockNumber": "0x100"}
        exchange_env["nonces"]["latest"] = 8
        row = _trade_row(status="released", eth_tx_hash="0xeth1", release_nonce=7)
        await esm._handle_released(cfg, row)
        # Deferred — still 'released', nothing broadcast.
        assert get_exchange_settlement("trade", 1)["status"] == "released"
        assert exchange_env["ait_sends"] == []

    @pytest.mark.asyncio
    async def test_concurrent_sweeps_serialize_on_shared_nonce_lock(self, exchange_env, monkeypatch):
        """ESCROW-SWEEP-NONCE-RACE-1 (#1920): the sell and exchange lanes
        share the escrow's nonce space. Two sweeps racing
        check→nonce→sign→intent→broadcast must serialize on
        ``AIT_ESCROW_SWEEP_LOCK`` — the loser sees the winner's persisted
        intent and defers, never signing a colliding nonce."""
        from wallet_app.bridge.bridge_db import insert_sell_lock

        sell_tx = "0x" + "a1" * 32
        assert insert_sell_lock(
            ait_tx_hash=sell_tx,
            shop_ait_address="0xsender",
            shop_eth_address=SELLER_ETH,
            amount_ait=Decimal("1"),
            status="released",
        )
        sell_row = get_sell_lock_by_ait_tx_hash(sell_tx)
        assert sell_row is not None
        sell_cfg = sellmon._sell_config()

        ex_row = _trade_row(1, status="released")
        ex_cfg = _cfg(exchange_env)
        ex_sweep_row = {**ex_row, "status": "settling"}

        # Widen the race window: the first nonce read inside the critical
        # section yields so the sibling lane reaches its own check. Without
        # the lock both lanes pass the union check before either writes its
        # intent and both broadcast at the same nonce.
        real_view = sellmon._account_view
        calls = 0

        async def _slow_view(address: str) -> tuple[int, Decimal]:
            nonlocal calls
            calls += 1
            if calls == 1:
                await asyncio.sleep(0.05)
            return await real_view(address)

        monkeypatch.setattr(sellmon, "_account_view", _slow_view)

        sell_outcome, ex_outcome = await asyncio.gather(
            sellmon._escrow_sweep(
                sell_cfg, sell_row, sell_cfg.treasury_address, "sell_settle", "settling", "queued_fee_settle"
            ),
            esm._escrow_sweep(ex_cfg, ex_sweep_row, "settling", "queued_fee_settle", expected_status="released"),
        )

        assert sorted([sell_outcome, ex_outcome]) == ["deferred", "sent"]
        assert len(exchange_env["ait_sends"]) == 1

        # Exactly one intent persisted across both tables, and the single
        # broadcast carries that row's nonce.
        sell_fresh = get_sell_lock_by_ait_tx_hash(sell_tx)
        ex_fresh = get_exchange_settlement("trade", 1)
        inflight = [r for r in (sell_fresh, ex_fresh) if r is not None and r["status"] == "settling"]
        assert len(inflight) == 1
        winner = inflight[0]
        assert winner["escrow_out_nonce"] is not None and winner["escrow_out_tx"]
        assert exchange_env["ait_sends"][0]["nonce"] == int(winner["escrow_out_nonce"])


# ---------------------------------------------------------------------------
# Cross-lane guards
# ---------------------------------------------------------------------------


class TestGuards:
    def test_sell_lane_skips_exchange_locks_flag_on(self, exchange_env, monkeypatch):
        assert sellmon._exchange_lock_lane(42) is True
        assert sellmon._exchange_lock_lane("42") is True
        assert sellmon._exchange_lock_lane("sellq_abc") is False
        assert sellmon._exchange_lock_lane(True) is False
        # #3050: the exclusion uses the exchange intake's positivity rule —
        # non-positive digit-ish values are NOT ceded; the sell lane claims
        # them so its orphan-refund path returns the AIT.
        assert sellmon._exchange_lock_lane(0) is False
        assert sellmon._exchange_lock_lane(-5) is False
        assert sellmon._exchange_lock_lane("0") is False
        assert sellmon._exchange_lock_lane("-5") is False
        assert sellmon._exchange_lock_lane(4.2) is False
        assert sellmon._exchange_lock_lane(None) is False
        monkeypatch.setenv("EXCHANGE_SETTLEMENT_ENABLED", "false")
        assert sellmon._exchange_lock_lane(42) is False

    def test_exchange_inflight_sweep_flag_gated(self, exchange_env, monkeypatch):
        sid = insert_exchange_settlement("trade", 99)
        update_exchange_settlement(sid, "settling", escrow_out_nonce=1, escrow_out_tx="{}")
        assert sellmon._exchange_inflight_sweep() is True
        monkeypatch.setenv("EXCHANGE_SETTLEMENT_ENABLED", "false")
        assert sellmon._exchange_inflight_sweep() is False

    def test_reserve_includes_exchange_rows(self, exchange_env):
        sid = insert_exchange_settlement("trade", 50, eth_amount=Decimal("0.002"))
        assert sid
        reserve = wdm._pending_eth_reserve()
        assert reserve == Decimal("0.002")

    def test_flag_off_disables(self, exchange_env, monkeypatch):
        monkeypatch.setenv("EXCHANGE_SETTLEMENT_ENABLED", "false")
        enabled, reason = esm.exchange_config_status()
        assert enabled is False and "disabled" in reason


# ---------------------------------------------------------------------------
# bridge_db additions — marks + prepay deposits
# ---------------------------------------------------------------------------


class TestLedgerAdditions:
    def test_monitor_mark_roundtrip(self, exchange_env):
        assert bridge_db.insert_monitor_mark("lock:0x1", detail="0xs", outcome="funded") is True
        assert bridge_db.insert_monitor_mark("lock:0x1") is False  # PK dedupe
        mark = bridge_db.monitor_mark("lock:0x1")
        assert mark["detail"] == "0xs" and mark["outcome"] == "funded"
        bridge_db.update_monitor_mark("lock:0x1", "ignored")
        assert bridge_db.monitor_mark("lock:0x1")["outcome"] == "ignored"

    def test_prepay_reserve_counts_only_uncredited(self, exchange_env):
        """#3369: uncredited exchange_prepay deposits reserve their ETH in
        the shared float; a 'credited' mark hands the liability to the
        exchange_prepaid term (no double count); terminal-but-unresolved
        marks (unattributable) keep reserving until an operator resolves
        the deposit; a status-flipped row leaves the term."""
        insert_exchange_prepay_deposit("0xres1", "0xfrom", Decimal("0.5"), SELLER_AIT)
        insert_exchange_prepay_deposit("0xres2", "0xfrom", Decimal("0.25"), SELLER_AIT)
        insert_monitor_mark("credit:0xres2", detail=SELLER_AIT, outcome="credited")
        insert_exchange_prepay_deposit("0xres3", "0xfrom", Decimal("0.125"), SELLER_AIT)
        insert_monitor_mark("credit:0xres3", detail=SELLER_AIT, outcome="unattributable")
        insert_exchange_prepay_deposit("0xres4", "0xfrom", Decimal("9"), SELLER_AIT)
        dep4 = bridge_db.get_deposit_by_tx_hash("0xres4")
        assert dep4 is not None
        assert bridge_db.update_deposit_status(dep4["id"], "rejected", expected_statuses={"exchange_prepay"})

        assert bridge_db.get_exchange_prepay_eth_reserve() == Decimal("0.625")
        # The reserve term itself sees the same sum — no other lane holds rows here.
        assert wdm._pending_eth_reserve() == Decimal("0.625")

    def test_exchange_prepay_deposit_stays_out_of_payout_lane(self, exchange_env):
        did = insert_exchange_prepay_deposit("0xpre", "0xfrom", Decimal("0.01"), "0xN0DE")
        assert did.startswith("deposit_")
        conn = bridge_db._connect_db()
        row = conn.execute("SELECT status, recipient, amount_ait FROM eth_deposits WHERE tx_hash = '0xpre'").fetchone()
        conn.close()
        assert row[0] == "exchange_prepay"
        assert row[1] == "EXCHANGE_DEPOSIT:0xN0DE"
        assert Decimal(str(row[2])) == Decimal("0")
        assert bridge_db.get_pending_deposits() == []


# ---------------------------------------------------------------------------
# C5 fixup — owner check, zero/dust fee handling, flag independence
# ---------------------------------------------------------------------------


class TestFixup:
    @pytest.mark.asyncio
    async def test_foreign_lock_refunded_not_funded(self, exchange_env):
        """A lock sent by anyone but the order owner is a stray — refunded
        to its sender, never posted as order backing."""
        cfg = _cfg(exchange_env)
        oid = _insert_order(exchange_env, order_type="SELL", funded_state="unfunded")
        stranger = "0x6666666666666666666666666666666666666666"
        lock = _lock_tx(oid, "0xforeign", stranger, 3_636_000_000)
        lock["recipient"] = exchange_env["escrow"]
        exchange_env["transfers"].append(lock)
        stats = await esm._scan_order_locks(cfg, head=1000)
        assert stats["funded"] == 0 and stats["refunds"] == 1
        assert not [p for p in exchange_env["posts"] if p["event"] == "order_funded"]
        row = get_exchange_settlement("order_refund", -oid)
        assert row is not None
        assert row["seller_address"] == stranger
        assert monitor_mark("lock:0xforeign")["outcome"] == "refunding"

    @pytest.mark.asyncio
    async def test_owner_lock_still_funds(self, exchange_env):
        """The owner check canonicalizes — same address in a different case
        spelling still funds its own order."""
        cfg = _cfg(exchange_env)
        owner = "0xabcdefabcdefabcdefabcdefabcdefabcdefabcd"
        oid = _insert_order(exchange_env, order_type="SELL", funded_state="unfunded", user_address=owner)
        lock = _lock_tx(oid, "0xown", "0xABCDEFABCDEFABCDEFABCDEFABCDEFABCDEFABCD", 3_636_000_000)
        lock["recipient"] = exchange_env["escrow"]
        exchange_env["transfers"].append(lock)
        stats = await esm._scan_order_locks(cfg, head=1000)
        assert stats["funded"] == 1

    @pytest.mark.asyncio
    async def test_zero_fee_settles_without_fee_leg(self, exchange_env):
        """EXCHANGE_FEE_PCT=0: leg 1 sealing settles the trade — no
        zero-value fee transfer to the treasury is ever signed."""
        cfg = _cfg(exchange_env)
        row = _trade_row(status="settling", escrow_out_nonce=3, escrow_out_tx="{}", fee_ait=Decimal("0"))
        leg1 = {
            "tx_hash": "0xleg1",
            "sender": exchange_env["escrow"],
            "recipient": BUYER_AIT,
            "value": 360_000_000,
            "block_height": 610,
            "status": "confirmed",
            "nonce": 3,
            "payload": {"exs_ref": row["id"], "reason": "settling"},
        }
        exchange_env["transfers"].append(leg1)
        exchange_env["escrow_nonce"] = 4
        await esm._resolve_sweep(cfg, row)
        fresh = get_exchange_settlement("trade", 1)
        assert fresh["status"] == "settled"
        assert fresh["settle_ait_tx_hash"] == "0xleg1"
        assert fresh["settle_fee_tx_hash"] is None
        assert exchange_env["ait_sends"] == []

    @pytest.mark.asyncio
    async def test_sub_unit_fee_settles_without_fee_leg(self, exchange_env):
        """A fee under one chain unit floors to zero — same skip as fee 0."""
        cfg = _cfg(exchange_env)
        row = _trade_row(
            status="settling",
            escrow_out_nonce=3,
            escrow_out_tx="{}",
            fee_ait=Decimal("0.00000001"),  # 1e-8 AIT < 1 unit (2.78e-8)
        )
        leg1 = {
            "tx_hash": "0xleg1",
            "sender": exchange_env["escrow"],
            "recipient": BUYER_AIT,
            "value": 360_000_000,
            "block_height": 610,
            "status": "confirmed",
            "nonce": 3,
            "payload": {"exs_ref": row["id"], "reason": "settling"},
        }
        exchange_env["transfers"].append(leg1)
        exchange_env["escrow_nonce"] = 4
        await esm._resolve_sweep(cfg, row)
        fresh = get_exchange_settlement("trade", 1)
        assert fresh["status"] == "settled"
        assert fresh["settle_ait_tx_hash"] == "0xleg1"
        assert exchange_env["ait_sends"] == []

    @pytest.mark.asyncio
    async def test_dust_remainder_skips_order_refund(self, exchange_env):
        """Cumulative-difference fees can leave a lock remainder below the
        sweep fee — refunding it would cost more than it returns."""
        cfg = _cfg(exchange_env)
        oid = _insert_order(
            exchange_env,
            order_type="SELL",
            status="filled",
            funded_state="funded",
            backing_tx_hash="0xback",
            locked_ticks=1_050_000_000,  # 10.5 AIT
        )
        _insert_trade(
            exchange_env,
            amount="10",
            fee_ait="0.495",
            sell_order_id=oid,
            settlement_state="settled",
        )
        # remainder = 10.5 − 10.495 = 0.005 AIT ≤ 0.01 sweep fee
        stats = await esm._scan_backing(cfg, head=1000)
        assert stats["refunds"] == 0
        assert get_exchange_settlement("order_refund", oid) is None

    @pytest.mark.asyncio
    async def test_above_dust_remainder_still_refunds(self, exchange_env):
        cfg = _cfg(exchange_env)
        oid = _insert_order(
            exchange_env,
            order_type="SELL",
            status="filled",
            funded_state="funded",
            backing_tx_hash="0xback2",
            locked_ticks=1_050_000_000,
        )
        _insert_trade(
            exchange_env,
            amount="10",
            fee_ait="0.45",
            sell_order_id=oid,
            settlement_state="settled",
        )
        # remainder = 0.05 AIT > 0.01 sweep fee → refund still created
        stats = await esm._scan_backing(cfg, head=1000)
        assert stats["refunds"] == 1
        assert get_exchange_settlement("order_refund", oid) is not None

    @pytest.mark.asyncio
    async def test_queued_fee_settle_with_zero_fee_settles(self, exchange_env):
        """A row parked by an older build with no fee owed settles instead
        of broadcasting a zero-value leg."""
        cfg = _cfg(exchange_env)
        row = _trade_row(
            status="queued_fee_settle",
            settle_ait_tx_hash="0xleg1",
            fee_ait=Decimal("0"),
        )
        await esm._resolve_sweep(cfg, row)
        fresh = get_exchange_settlement("trade", 1)
        assert fresh["status"] == "settled"
        assert exchange_env["ait_sends"] == []

    @pytest.mark.asyncio
    async def test_monitor_runs_with_sell_flag_unset(self, exchange_env, monkeypatch):
        """The exchange lane shares the escrow key slot but not the sell
        feature flag — a full poll works with SELL_ESCROW_ENABLED unset."""
        monkeypatch.delenv("SELL_ESCROW_ENABLED", raising=False)
        summary = await esm.poll_exchange_settlements_once()
        assert summary["skipped"] is False
        assert "locks" in summary and "credits" in summary


@pytest.mark.asyncio
async def test_loop_warns_on_preflight_skip(exchange_env, monkeypatch, caplog):
    """#2354: a skipped poll must surface in the journal — the 19→21 Nov
    escrow-key outage ran ~2 days silent because skips only reached DEBUG."""

    async def _skipped(dedup=None):
        return {"skipped": True, "reason": "escrow key slot unusable: missing"}

    monkeypatch.setattr(esm, "poll_exchange_settlements_once", _skipped)
    monkeypatch.setenv("EXCHANGE_SETTLEMENT_POLL_INTERVAL", "1")
    with caplog.at_level(logging.WARNING, logger="wallet_app.bridge.exchange_settlement_monitor"):
        task = asyncio.create_task(esm.exchange_settlement_loop())
        await asyncio.sleep(0.3)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert "Exchange settlement monitor poll skipped (1 consecutive): escrow key slot unusable" in caplog.text


class TestCanonicalAndDepthGuards:
    """#2888/AUDIT-MONEY-58: the exchange lane funded orders and released ETH
    on a depth-0 'confirmed' lock — no seal-depth, no canonical recheck, no
    daily cap. The sell lane's #1269/#2889 guards are now ported."""

    @pytest.mark.asyncio
    async def test_shallow_lock_waits_for_seal_depth(self, exchange_env):
        """A lock sealed fewer than EXCHANGE_SETTLEMENT_SEAL_DEPTH blocks
        below head is neither funded nor refunded — unmarked, retried."""
        cfg = _cfg(exchange_env)
        oid = _insert_order(exchange_env, funded_state="unfunded")
        lock = _lock_tx(oid, "0xshallow", SELLER_AIT, 3_636_000_000)
        lock["block_height"] = 999  # head=1000 -> depth 1 < seal_depth 3
        lock["recipient"] = exchange_env["escrow"]
        exchange_env["transfers"].append(lock)

        stats = await esm._scan_order_locks(cfg, head=1000)
        assert stats["funded"] == 0 and stats["refunds"] == 0
        assert not any(p["event"] == "order_funded" for p in exchange_env["posts"])
        assert monitor_mark("lock:0xshallow") is None

        # Three more blocks bury the lock -> funded on the next scan.
        stats = await esm._scan_order_locks(cfg, head=1003)
        assert stats["funded"] == 1
        assert any(p["event"] == "order_funded" for p in exchange_env["posts"])

    @pytest.mark.asyncio
    async def test_reorged_lock_never_releases_eth(self, exchange_env):
        """The settlement row's recorded lock tx vanished from the canonical
        chain — the ETH release must refuse, fail closed, and stay visible."""
        cfg = _cfg(exchange_env)
        row = _trade_row(lock_tx_hash="0x" + "aa" * 32)
        exchange_env["canonical_txs"] = {"0x" + "aa" * 32: None}

        # #5016: the reorg verdict is earned by repeated consecutive absences
        # — one 404 waits; the third in a row verdicts.
        await esm._handle_locked(cfg, row)
        assert "no longer canonically sealed" not in str(get_exchange_settlement("trade", 1)["error"] or "")
        await esm._handle_locked(cfg, get_exchange_settlement("trade", 1))
        await esm._handle_locked(cfg, get_exchange_settlement("trade", 1))
        fresh = get_exchange_settlement("trade", 1)
        assert fresh["status"] == "locked"
        assert "no longer canonically sealed" in str(fresh["error"])
        assert exchange_env["eth_sends"] == []

    @pytest.mark.asyncio
    async def test_shallow_canonical_lock_waits_for_depth(self, exchange_env):
        """The lock re-sealed near head — canonical but not yet deep enough;
        the release waits rather than paying against a depth-0 backing."""
        cfg = _cfg(exchange_env)
        row = _trade_row(lock_tx_hash="0x" + "bb" * 32)
        exchange_env["canonical_txs"] = {
            "0x" + "bb" * 32: {"status": "confirmed", "block_height": 999, "block_hash": "0x" + "cc" * 32}
        }

        await esm._handle_locked(cfg, row)
        assert get_exchange_settlement("trade", 1)["status"] == "locked"
        assert exchange_env["eth_sends"] == []

        # Deep enough now -> releases.
        exchange_env["canonical_txs"] = {}
        exchange_env["chain_height"] = 1004
        await esm._handle_locked(cfg, get_exchange_settlement("trade", 1))
        assert len(exchange_env["eth_sends"]) == 1

    @pytest.mark.asyncio
    async def test_daily_cap_parks_release(self, exchange_env, monkeypatch):
        """EXCHANGE_SETTLEMENT_MAX_ETH_PER_DAY bounds the 24h release window —
        the sell lane's daily cap the exchange duplicate omitted."""
        monkeypatch.setenv("EXCHANGE_SETTLEMENT_MAX_ETH_PER_DAY", "0.0005")
        cfg = _cfg(exchange_env)
        row = _trade_row(lock_tx_hash="0x" + "dd" * 32)

        await esm._handle_locked(cfg, row)
        fresh = get_exchange_settlement("trade", 1)
        assert fresh["status"] == "queued_reserve"
        assert "MAX_ETH_PER_DAY" in str(fresh["error"])
        assert exchange_env["eth_sends"] == []

    @pytest.mark.asyncio
    async def test_reorged_lock_refuses_settle_sweep(self, exchange_env):
        """A released row whose inbound lock reorged out must not sweep AIT
        to treasury — the outflow would be unbacked."""
        cfg = _cfg(exchange_env)
        row = _trade_row(status="released", lock_tx_hash="0x" + "ee" * 32)
        exchange_env["canonical_txs"] = {"0x" + "ee" * 32: None}

        outcome = await esm._escrow_sweep(cfg, row, "settling", "queued_fee_settle", expected_status="released")
        assert outcome == "deferred"  # #5016: one absence waits
        outcome = await esm._escrow_sweep(cfg, row, "settling", "queued_fee_settle", expected_status="released")
        assert outcome == "deferred"
        outcome = await esm._escrow_sweep(cfg, row, "settling", "queued_fee_settle", expected_status="released")
        assert outcome == "reorged"
        fresh = get_exchange_settlement("trade", 1)
        assert fresh["status"] == "needs_review_sweep"
        assert exchange_env["ait_sends"] == []

    @pytest.mark.asyncio
    async def test_reorged_lock_refuses_order_refund(self, exchange_env):
        """Same gate on the refund spine: an order_refund row whose lock
        vanished parks for operator review instead of paying float."""
        cfg = _cfg(exchange_env)
        sid = insert_exchange_settlement(
            "order_refund",
            -77,
            seller_address=SELLER_AIT,
            amount_ait=Decimal("2"),
            fee_ait=Decimal(0),
            lock_tx_hash="0x" + "ff" * 32,
        )
        assert sid
        exchange_env["canonical_txs"] = {"0x" + "ff" * 32: None}

        # #5016: one absence waits; the third consecutive one verdicts.
        await esm._process_settlement(cfg, get_exchange_settlement("order_refund", -77))
        assert get_exchange_settlement("order_refund", -77)["status"] != "needs_review_sweep"
        await esm._process_settlement(cfg, get_exchange_settlement("order_refund", -77))
        await esm._process_settlement(cfg, get_exchange_settlement("order_refund", -77))
        fresh = get_exchange_settlement("order_refund", -77)
        assert fresh["status"] == "needs_review_sweep"
        assert exchange_env["ait_sends"] == []


class TestOutflowSealDepthGate:
    """#2891: ``_handle_sealed_sweep`` writes terminal/leg-advance status on a
    depth-0 'sealed' match — the same reorg hole the sell lane had. The gate
    requires canonical seal + ``cfg.seal_depth`` before any of it."""

    @pytest.mark.asyncio
    async def test_shallow_leg1_seal_waits_for_depth(self, exchange_env):
        """Leg-1 outflow sealed only at the tip must not advance to leg 2 —
        no settle_ait_tx_hash, no fee-leg broadcast."""
        cfg = _cfg(exchange_env)
        row = _trade_row(status="settling", escrow_out_nonce=3, escrow_out_tx="{}")
        leg1 = {
            "tx_hash": "0xshallow1",
            "sender": exchange_env["escrow"],
            "recipient": BUYER_AIT,
            "value": 360_000_000,
            "block_height": 1000,
            "status": "confirmed",
            "nonce": 3,
            "payload": {"exs_ref": row["id"], "reason": "settling"},
        }
        exchange_env["transfers"].append(leg1)
        exchange_env["escrow_nonce"] = 4
        # Canonical agrees sealed — but at the tip, depth 0 < seal_depth 3.
        exchange_env["canonical_txs"] = {
            "0xshallow1": {"tx_hash": "0xshallow1", "status": "confirmed", "block_height": 1000, "block_hash": None}
        }
        await esm._resolve_sweep(cfg, row)
        fresh = get_exchange_settlement("trade", 1)
        assert fresh["status"] == "settling"
        assert not fresh["settle_ait_tx_hash"]
        assert exchange_env["ait_sends"] == []

        # Buried deep enough — the same match advances to leg 2.
        exchange_env["canonical_txs"] = {
            "0xshallow1": {"tx_hash": "0xshallow1", "status": "confirmed", "block_height": 900, "block_hash": None}
        }
        await esm._resolve_sweep(cfg, row)
        fresh = get_exchange_settlement("trade", 1)
        assert fresh["settle_ait_tx_hash"] == "0xshallow1"
        assert fresh["status"] == "settling"  # leg 2 now in flight
        assert exchange_env["ait_sends"]  # leg-2 fee sweep broadcast

    @pytest.mark.asyncio
    async def test_phantom_leg_seal_never_advances(self, exchange_env):
        """Depth-0 view shows a matching leg-1 outflow but the canonical
        chain reorged it out — the nonce logic decides, never a leg advance."""
        cfg = _cfg(exchange_env)
        row = _trade_row(status="settling", escrow_out_nonce=3, escrow_out_tx="{}")
        leg1 = {
            "tx_hash": "0xphantom1",
            "sender": exchange_env["escrow"],
            "recipient": BUYER_AIT,
            "value": 360_000_000,
            "block_height": 1000,
            "status": "confirmed",
            "nonce": 3,
            "payload": {"exs_ref": row["id"], "reason": "settling"},
        }
        exchange_env["transfers"].append(leg1)
        exchange_env["canonical_txs"] = {"0xphantom1": None}
        exchange_env["escrow_nonce"] = 4  # nonce consumed by a foreign tx
        await esm._resolve_sweep(cfg, row)
        fresh = get_exchange_settlement("trade", 1)
        assert fresh["status"] == "needs_review_sweep"
        assert not fresh["settle_ait_tx_hash"]
        assert exchange_env["ait_sends"] == []

    @pytest.mark.asyncio
    async def test_phantom_refund_seal_never_refunds(self, exchange_env):
        """Same phantom on the refund leg with the nonce still free — the
        stored blob re-broadcasts; the row must not read 'refunded'."""
        cfg = _cfg(exchange_env)
        blob = {"type": "TRANSFER", "nonce": 3, "to": SELLER_AIT}
        row = _trade_row(status="refunding", escrow_out_nonce=3, escrow_out_tx=json.dumps(blob))
        refund = {
            "tx_hash": "0xphantom2",
            "sender": exchange_env["escrow"],
            "recipient": SELLER_AIT,
            "value": 361_800_000,  # (10 + 0.05 fee) AIT in chain units
            "block_height": 1000,
            "status": "confirmed",
            "nonce": 3,
            "payload": {"exs_ref": row["id"], "reason": "refunding"},
        }
        exchange_env["transfers"].append(refund)
        exchange_env["canonical_txs"] = {"0xphantom2": None}
        exchange_env["escrow_nonce"] = 3  # nonce still free
        await esm._resolve_sweep(cfg, row)
        fresh = get_exchange_settlement("trade", 1)
        assert fresh["status"] == "refunding"
        assert not fresh["refund_tx_hash"]
        assert exchange_env["ait_sends"][-1] == blob


class TestReleaseAdmissibleStatusGate:
    """#2893: ``_release_eth_for_settlement`` CAS-predicated on whatever status
    the ledger held — a resolved/abandoned row was flipped back to
    'releasing' and ETH broadcast anyway."""

    @pytest.mark.asyncio
    async def test_release_refuses_settled_row(self, exchange_env):
        """A 'settled' ledger row with a stale 'locked' snapshot must not
        broadcast a second ETH payout to the seller."""
        cfg = _cfg(exchange_env)
        row = _trade_row(status="locked")
        sid = str(get_exchange_settlement("trade", 1)["id"])
        # The row resolves while the release pass holds its 'locked' snapshot.
        update_exchange_settlement(sid, "settled")
        stale = {**row, "status": "locked"}

        await esm._release_eth_for_settlement(cfg, stale)

        assert exchange_env["eth_sends"] == []
        assert get_exchange_settlement("trade", 1)["status"] == "settled"

    @pytest.mark.asyncio
    async def test_release_refuses_failed_row(self, exchange_env):
        """Same gate on a terminal 'failed' row — not release-admissible."""
        cfg = _cfg(exchange_env)
        row = _trade_row(status="locked")
        sid = str(get_exchange_settlement("trade", 1)["id"])
        update_exchange_settlement(sid, "failed")
        stale = {**row, "status": "locked"}

        await esm._release_eth_for_settlement(cfg, stale)

        assert exchange_env["eth_sends"] == []
        assert get_exchange_settlement("trade", 1)["status"] == "failed"


class TestReleaseReserveSelfExclusion:
    """#2894: same double-count as the sell lane — the settlement's own
    eth_amount sits in _EXCHANGE_SETTLEMENT_RESERVE_STATUSES, so
    _pending_eth_reserve() counted it AND the check subtracted it again
    inside `required`."""

    @pytest.mark.asyncio
    async def test_max_size_release_not_double_counted(self, exchange_env):
        exchange_env["eth_balance"] = Decimal("0.022")
        row = _trade_row(ref_id=61, eth_amount=Decimal("0.01"), status="locked")
        cfg = _cfg(exchange_env)

        await esm._release_eth_for_settlement(cfg, row)

        assert len(exchange_env["eth_sends"]) == 1
        assert get_exchange_settlement("trade", 61)["status"] == "releasing"

    @pytest.mark.asyncio
    async def test_other_pending_settlements_still_reserve(self, exchange_env):
        """Exclusion is by row id — a second open settlement's eth_amount
        still counts against the float."""
        exchange_env["eth_balance"] = Decimal("0.022")
        _trade_row(ref_id=62, eth_amount=Decimal("0.05"), status="locked")
        row = _trade_row(ref_id=63, eth_amount=Decimal("0.01"), status="locked")
        cfg = _cfg(exchange_env)

        await esm._release_eth_for_settlement(cfg, row)

        assert exchange_env["eth_sends"] == []
        assert get_exchange_settlement("trade", 63)["status"] == "queued_reserve"


class TestExchangeConfigEnvValidation:
    """#2895: the exchange lane shares _decimal_env (non-finite caps) and
    had the same raw int() seal-depth parse as the sell lane."""

    @pytest.mark.parametrize("bad", ["Infinity", "-Infinity", "NaN"])
    def test_non_finite_cap_refuses_config(self, exchange_env, monkeypatch, bad):
        monkeypatch.setenv("EXCHANGE_SETTLEMENT_MAX_ETH_PER_TX", bad)
        with pytest.raises(ValueError, match="EXCHANGE_SETTLEMENT_MAX_ETH_PER_TX"):
            _cfg(exchange_env)

    @pytest.mark.parametrize("bad", ["0", "-2", "abc"])
    def test_seal_depth_must_be_positive(self, exchange_env, monkeypatch, bad):
        monkeypatch.setenv("EXCHANGE_SETTLEMENT_SEAL_DEPTH", bad)
        with pytest.raises(ValueError, match="EXCHANGE_SETTLEMENT_SEAL_DEPTH"):
            _cfg(exchange_env)

    def test_seal_depth_falls_back_to_bridge_confirmations(self, exchange_env, monkeypatch):
        monkeypatch.delenv("EXCHANGE_SETTLEMENT_SEAL_DEPTH", raising=False)
        monkeypatch.setenv("BRIDGE_CONFIRMATIONS", "9")
        assert _cfg(exchange_env).seal_depth == 9


class TestReleaseAmountGuard:
    """#2896: _release_eth_for_settlement lacked the sell lane's
    amount_eth <= 0 guard — a corrupt trades.total (zero/negative ETH
    owed) reached gas estimation and signing."""

    @pytest.mark.parametrize("bad_amount", ["0", "-0.5"])
    @pytest.mark.asyncio
    async def test_non_positive_amount_refuses_release(self, exchange_env, bad_amount):
        row = _trade_row(ref_id=71, eth_amount=Decimal(bad_amount), status="locked")
        cfg = _cfg(exchange_env)

        with pytest.raises(RuntimeError, match="no ETH amount"):
            await esm._release_eth_for_settlement(cfg, row)

        assert exchange_env["eth_sends"] == []
        assert get_exchange_settlement("trade", 71)["status"] == "locked"


class TestStrandedLockParking:
    """#2897: a 'duplicate'/'no_sender' outcome used to leave only a monitor
    mark — the stranded AIT had no ledger row and no recurring alert. Now
    a parked ``needs_review_sweep`` order_refund row keeps it on the
    operator worklist without the driver ever auto-processing it."""

    @pytest.mark.asyncio
    async def test_duplicate_outcome_parks_operator_row(self, exchange_env):
        cfg = _cfg(exchange_env)
        stranger = "0x6666666666666666666666666666666666666666"
        oid = _insert_order(exchange_env, order_type="SELL", funded_state="unfunded")
        # Hold the -order_id slot so the next inbound lock dedupes out.
        insert_exchange_settlement(
            "order_refund",
            -oid,
            seller_address=stranger,
            amount_ait=Decimal("1"),
            fee_ait=Decimal(0),
        )
        tx_hash = "0x" + "d" * 64

        outcome = await esm._ensure_order_refund(cfg, oid, stranger, Decimal("2"), tx_hash, remainder=False)

        assert outcome == "duplicate"
        parked = get_exchange_settlement("order_refund", esm._lock_refund_ref_id(tx_hash))
        assert parked is not None
        assert parked["status"] == "needs_review_sweep"
        assert parked["lock_tx_hash"] == tx_hash
        assert parked["seller_address"] == stranger
        assert Decimal(str(parked["amount_ait"])) == Decimal("2")
        assert "operator refund needed" in (parked["error"] or "")
        # The driver treats needs_review_sweep as terminal — parked, never spent.
        await esm._process_settlement(cfg, parked)
        assert get_exchange_settlement("order_refund", esm._lock_refund_ref_id(tx_hash))["status"] == "needs_review_sweep"

    @pytest.mark.asyncio
    async def test_repark_dedupes_on_lock_ref_id(self, exchange_env):
        """A second 'duplicate' for the same lock must not stack rows —
        the lock-derived ref_id makes the park itself idempotent."""
        cfg = _cfg(exchange_env)
        stranger = "0x6666666666666666666666666666666666666666"
        oid = _insert_order(exchange_env, order_type="SELL", funded_state="unfunded")
        insert_exchange_settlement(
            "order_refund",
            -oid,
            seller_address=stranger,
            amount_ait=Decimal("1"),
            fee_ait=Decimal(0),
        )
        tx_hash = "0x" + "e" * 64
        for _ in range(2):
            outcome = await esm._ensure_order_refund(cfg, oid, stranger, Decimal("2"), tx_hash, remainder=False)
            assert outcome == "duplicate"
        conn = bridge_db._connect_db()
        n = conn.execute("SELECT COUNT(*) FROM exchange_settlements WHERE lock_tx_hash = ?", (tx_hash,)).fetchone()[0]
        conn.close()
        assert n == 1

    @pytest.mark.asyncio
    async def test_no_sender_outcome_parks_row_without_address(self, exchange_env):
        cfg = _cfg(exchange_env)
        oid = _insert_order(exchange_env, order_type="SELL", funded_state="unfunded")
        tx_hash = "0x" + "f" * 64

        outcome = await esm._ensure_order_refund(cfg, oid, "", Decimal("1.5"), tx_hash, remainder=False)

        assert outcome == "no_sender"
        parked = get_exchange_settlement("order_refund", esm._lock_refund_ref_id(tx_hash))
        assert parked is not None
        assert parked["status"] == "needs_review_sweep"
        assert parked["seller_address"] is None
        assert parked["lock_tx_hash"] == tx_hash


# ---------------------------------------------------------------------------
# #3050 — sell_quote lane arbitration (AUDIT-EXCHANGE-LOCK-ARBITRATION-1)
# ---------------------------------------------------------------------------


# Every payload.sell_quote shape freeform JSON can carry. The invariant the
# fix restores: with EXCHANGE_SETTLEMENT_ENABLED on, the sell lane's
# exclusion and the exchange lane's intake are the SAME predicate — every
# value lands in exactly one lane, never both, never neither.
_SELL_QUOTE_VARIANTS: list[Any] = [
    42,
    "42",
    "007",  # leading zeros still name a positive order id
    0,
    -7,
    -123,
    "0",
    "00",
    "-7",
    "sellq_abc123",  # ETH-7 quote id -> sell lane
    "0x42",
    "4.2",
    " 42",
    "",
    4.2,
    True,
    False,
    None,
    [],
    {"order": 1},
]


class TestSellQuoteArbitration:
    """#3050: the two escrow lanes must partition payload.sell_quote — the
    pre-fix rules disagreed on non-positive digit-ish values (sell lane
    ceded them, exchange intake rejected them) and the locked AIT stranded
    in escrow with no refund and no alert."""

    @pytest.mark.parametrize("value", _SELL_QUOTE_VARIANTS)
    def test_lane_predicates_partition_every_value(self, exchange_env, value):
        """Killer pin: the sell lane skips a lock iff the exchange lane
        claims it — the predicates are exact complements for EVERY input."""
        assert sellmon._exchange_lock_lane(value) == (esm._exchange_order_id(value) is not None)

    @pytest.mark.parametrize("value", _SELL_QUOTE_VARIANTS)
    @pytest.mark.asyncio
    async def test_scans_partition_every_lock(self, exchange_env, value):
        """Scan-level pin: one tx, both lanes' real scans — exactly one
        lane touches it. Exchange-claimed values get an exchange outcome
        (funded or order_refund); everything else becomes a sell-lane lock
        row (orphaned when no sellq_* quote matches)."""
        cfg_x = _cfg(exchange_env)
        cfg_s = sellmon._sell_config()
        tx_hash = "0xarb" + str(abs(hash(repr(value))) % 10**60).zfill(60)
        lock = _lock_tx(value, tx_hash, "0x" + "77" * 20, 360_000_000)  # 10 AIT
        lock["recipient"] = exchange_env["escrow"]
        if value is None:
            # The missing-key shape resolves identically via .get — pin it.
            lock["payload"] = {}
        exchange_env["transfers"].append(lock)

        xstats = await esm._scan_order_locks(cfg_x, head=1000)
        sstats = await sellmon._scan_escrow_locks(cfg_s)

        if esm._exchange_order_id(value) is not None:
            assert xstats["scanned"] == 1
            assert sstats["recorded"] == 0
            assert get_sell_lock_by_ait_tx_hash(tx_hash) is None
        else:
            assert xstats["scanned"] == 0
            assert monitor_mark(f"lock:{tx_hash}") is None
            assert sstats["recorded"] == 1
            row = get_sell_lock_by_ait_tx_hash(tx_hash)
            assert row is not None and row["status"] == "orphaned"

    @pytest.mark.parametrize("value", [0, -7, "0", "00"])
    @pytest.mark.asyncio
    async def test_nonpositive_sell_quote_orphan_refunded(self, exchange_env, value):
        """The issue's repro: sell_quote=0/-N/"0" used to be skipped by BOTH
        lanes — never credited, refunded, marked or alerted. Now the sell
        lane claims it and the orphan path returns the AIT to the sender."""
        from aitbc.utils import ait_to_units

        cfg_x = _cfg(exchange_env)
        sender = "0x" + "77" * 20
        lock = _lock_tx(value, "0xstranded", sender, 360_000_000)  # 10 AIT
        lock["recipient"] = exchange_env["escrow"]
        exchange_env["transfers"].append(lock)

        # Exchange lane: rejects the value, touches nothing.
        xstats = await esm._scan_order_locks(cfg_x, head=1000)
        assert xstats["scanned"] == 0
        assert monitor_mark("lock:0xstranded") is None
        assert not exchange_env["posts"]

        # Sell lane: records the lock; the orphan window is already past
        # (lock height 600 vs head 1000, orphan_blocks 150) so the same
        # poll broadcasts the refund sweep escrow -> sender.
        summary = await sellmon.poll_sells_once()
        assert summary["recorded"] == 1
        row = get_sell_lock_by_ait_tx_hash("0xstranded")
        assert row is not None
        sends = exchange_env["ait_sends"]
        assert len(sends) == 1
        assert sends[0]["to"].lower() == sender.lower()
        assert sends[0]["amount"] == ait_to_units(Decimal("10"))
        assert sends[0]["payload"]["sell_ref"] == "0xstranded"
        assert row["status"] == "refunding"

        # Sealed outflow -> the row resolves 'refunded': money came back.
        outflow = {
            "tx_hash": "0x" + "99" * 32,
            "sender": exchange_env["escrow"],
            "recipient": sends[0]["to"],
            "value": sends[0]["amount"],
            "payload": {"sell_ref": "0xstranded"},
            "block_height": 950,
            "nonce": 0,
            "status": "confirmed",
            "type": "TRANSFER",
        }
        exchange_env["transfers"] = [lock, outflow]
        await sellmon.poll_sells_once()
        row = get_sell_lock_by_ait_tx_hash("0xstranded")
        assert row is not None and row["status"] == "refunded"

    @pytest.mark.asyncio
    async def test_positive_order_id_still_exchange_lane_end_to_end(self, exchange_env):
        """Control: a real order id is claimed by the exchange lane only —
        the sell scan records nothing and order_funded posts."""
        cfg_x = _cfg(exchange_env)
        cfg_s = sellmon._sell_config()
        oid = _insert_order(exchange_env, order_type="SELL", funded_state="unfunded", user_address="0x" + "77" * 20)
        lock = _lock_tx(oid, "0xorderlock", "0x" + "77" * 20, 360_000_000)
        lock["recipient"] = exchange_env["escrow"]
        exchange_env["transfers"].append(lock)

        xstats = await esm._scan_order_locks(cfg_x, head=1000)
        sstats = await sellmon._scan_escrow_locks(cfg_s)
        assert xstats["funded"] == 1
        assert sstats["recorded"] == 0
        assert get_sell_lock_by_ait_tx_hash("0xorderlock") is None


def test_config_prefers_internal_api_key(exchange_env, monkeypatch):
    """#3048: once the operator provisions EXCHANGE_INTERNAL_API_KEY the
    exchange stops accepting the broader EXCHANGE_API_KEY on the
    settlement endpoint — the monitor must send the narrow credential."""
    monkeypatch.setenv("EXCHANGE_INTERNAL_API_KEY", "internal-secret")
    assert _cfg(exchange_env).api_key == "internal-secret"
    monkeypatch.delenv("EXCHANGE_INTERNAL_API_KEY")
    assert _cfg(exchange_env).api_key == "test-internal-key"


class TestPreIntentReleaseRetry:
    """#3328: a transient pre-intent release failure must never reach the
    not-sent resolver — the settlement stays 'locked' and retries."""

    @pytest.mark.asyncio
    async def test_transient_gas_rpc_leaves_settlement_for_retry(self, exchange_env, monkeypatch):
        import httpx

        cfg = _cfg(exchange_env)
        row = _trade_row()

        async def _gas_down():
            raise httpx.ConnectError("rpc down")

        monkeypatch.setattr(wdm, "_eth_gas_price", _gas_down)
        await esm._handle_locked(cfg, row)

        fresh = get_exchange_settlement("trade", 1)
        # Pre-intent failure: still 'locked', no intent, no refund leg.
        assert fresh["status"] == "locked"
        assert not fresh["eth_tx_hash"] and fresh["release_nonce"] is None
        assert exchange_env["eth_sends"] == []
        assert exchange_env["ait_sends"] == []

        # RPC heals — the next admission releases.
        async def _coro(value):
            return value

        monkeypatch.setattr(wdm, "_eth_gas_price", lambda: _coro(1_000_000_000))
        await esm._handle_locked(cfg, get_exchange_settlement("trade", 1))
        fresh = get_exchange_settlement("trade", 1)
        assert fresh["status"] == "releasing"
        assert len(exchange_env["eth_sends"]) == 1


class TestPerPollScanBounds:
    """#3373: per-poll work must not scale with all history — synced mirror
    rows, resolved stray locks, and credited prepay deposits are bounded
    by marks instead of being re-scanned (and re-posted) every poll."""

    @pytest.mark.asyncio
    async def test_mirror_pass_skips_synced_rows(self, exchange_env):
        """A trade whose mirror already sits at the ledger status is marked
        ``mirror:<ref>`` and the next pass never opens exchange.db for it."""
        cfg = _cfg(exchange_env)
        tid = _insert_trade(exchange_env, settlement_state="settled")
        sid = insert_exchange_settlement("trade", tid)
        update_exchange_settlement(sid, "settled")
        await esm._mirror_pass(cfg)  # first pass: reads mirror, marks synced
        assert monitor_mark(f"mirror:{tid}")["detail"] == "settled"
        with patch(
            "wallet_app.bridge.exchange_settlement_driver._ro_one",
            side_effect=AssertionError("exchange.db read on a synced row"),
        ):
            await esm._mirror_pass(cfg)
        assert [p for p in exchange_env["posts"] if p["event"] == "trade_state"] == []

    @pytest.mark.asyncio
    async def test_mirror_pass_missing_trade_is_terminal_unknown_once(self, exchange_env, caplog):
        """A settlement row whose trade is gone from exchange.db (written
        off / pruned) logs ONE error, gets a ``mirror_absent`` mark, and is
        never replayed — previously it replayed-from-'locked' and 404-posted
        every poll."""
        cfg = _cfg(exchange_env)
        sid = insert_exchange_settlement("trade", 999999)  # deliberately no trades row
        update_exchange_settlement(sid, "settled")
        with caplog.at_level(logging.ERROR):
            await esm._mirror_pass(cfg)
            await esm._mirror_pass(cfg)
        errs = [r for r in caplog.records if r.levelno >= logging.ERROR and "999999" in r.getMessage()]
        assert len(errs) == 1
        assert monitor_mark("mirror_absent:999999") is not None
        assert exchange_env["posts"] == []
        # The absent mark filters the row out of the pass entirely.
        with patch(
            "wallet_app.bridge.exchange_settlement_driver._ro_one",
            side_effect=AssertionError("exchange.db read on an absent-marked row"),
        ):
            await esm._mirror_pass(cfg)

    @pytest.mark.asyncio
    async def test_mirror_pass_reprocesses_on_status_change(self, exchange_env):
        """The sync mark records WHICH status was replayed — a ledger
        transition re-opens the row for the next pass."""
        cfg = _cfg(exchange_env)
        tid = _insert_trade(exchange_env, settlement_state="locked")
        sid = insert_exchange_settlement("trade", tid)
        update_exchange_settlement(sid, "releasing")
        await esm._mirror_pass(cfg)
        assert monitor_mark(f"mirror:{tid}")["detail"] == "releasing"
        n_posts = len(exchange_env["posts"])
        await esm._mirror_pass(cfg)  # synced at 'releasing' — quiet
        assert len(exchange_env["posts"]) == n_posts
        update_exchange_settlement(sid, "settled")
        await esm._mirror_pass(cfg)  # status moved — replays the new path
        assert len(exchange_env["posts"]) > n_posts
        assert monitor_mark(f"mirror:{tid}")["detail"] == "settled"

    def test_prepay_rows_exclude_marked_deposits(self, exchange_env):
        """Deposits carrying a terminal ``credit:`` mark never leave the
        SQL — the scan set is only rows still owed a decision."""
        insert_exchange_prepay_deposit("0xold1", "0xfrom", Decimal("0.01"), SELLER_AIT)
        insert_exchange_prepay_deposit("0xold2", "0xfrom", Decimal("0.01"), SELLER_AIT)
        insert_exchange_prepay_deposit("0xfresh", "0xfrom", Decimal("0.01"), SELLER_AIT)
        insert_monitor_mark("credit:0xold1", outcome="credited")
        insert_monitor_mark("credit:0xold2", outcome="unattributable")
        rows = esm._bridge_db_prepay_rows()
        assert [r[1] for r in rows] == ["0xfresh"]  # (deposit_id, tx_hash, tag_address, amount_eth)

    @pytest.mark.asyncio
    async def test_straylock_mark_skips_resolved_orders(self, exchange_env):
        """An order whose remainder already refunded is marked
        ``straylock:<id>`` — the next scan makes no per-order trade reads."""
        cfg = _cfg(exchange_env)
        oid = _insert_order(
            exchange_env,
            status="expired",
            funded_state="backing_expired",
            backing_tx_hash="0xback",
            locked_ticks=1_500_000_000,
        )
        _insert_trade(exchange_env, amount="10", fee_ait="0.05", sell_order_id=oid, settlement_state="settled")
        stats = {"refunds": 0}
        await esm._refund_stranded_locks(cfg, stats)
        assert stats["refunds"] == 1
        assert monitor_mark(f"straylock:{oid}")["outcome"] == "refunding"
        real_ro_all = esm._ro_all

        def _guard_ro_all(cfg_, sql, params=()):
            if "FROM trades" in sql:
                raise AssertionError("per-order trade query on a resolved order")
            return real_ro_all(cfg_, sql, params)

        with patch("wallet_app.bridge.exchange_settlement_monitor._ro_all", _guard_ro_all):
            await esm._refund_stranded_locks(cfg, {})

    @pytest.mark.asyncio
    async def test_straylock_no_remainder_marked_terminal(self, exchange_env):
        """A fully-drawn lock marks ``no_remainder`` — the remainder can
        only shrink, so the order is never re-evaluated."""
        cfg = _cfg(exchange_env)
        oid = _insert_order(
            exchange_env,
            status="expired",
            funded_state="backing_expired",
            backing_tx_hash="0xback",
            locked_ticks=1_000_000_000,  # 10 AIT locked
        )
        _insert_trade(exchange_env, amount="10", fee_ait="0", sell_order_id=oid, settlement_state="settled")
        stats = {"refunds": 0}
        await esm._refund_stranded_locks(cfg, stats)
        assert stats["refunds"] == 0
        assert monitor_mark(f"straylock:{oid}")["outcome"] == "no_remainder"
        assert get_exchange_settlement("order_refund", oid) is None


# ---------------------------------------------------------------------------
# #5013/#5014 — redrive recovery + refund-after-ETH-paid guards
# ---------------------------------------------------------------------------


def _redrive_args(ref, **kw):
    from types import SimpleNamespace

    base = {"ref": ref, "confirm": True, "note": "audit repro", "operator": "op", "lane": None, "tx": None, "reason": "r"}
    base.update(kw)
    return SimpleNamespace(**base)


def _xadmin():
    from wallet_app.bridge import exchange_settlement_admin as xadmin

    return xadmin


def _sweep_blob(row_id: str, lane: str, nonce: int = 7) -> str:
    """A persisted escrow-sweep intent as _escrow_sweep writes it (shape only)."""
    reason = "settling" if lane == "settle" else "refunding"
    return json.dumps(
        {
            "to": BUYER_AIT if lane == "settle" else SELLER_AIT,
            "nonce": nonce,
            "payload": {"exs_ref": str(row_id), "reason": reason},
            "signature": "ab" * 65,
        }
    )


ETH_HASH = "0x" + "ee" * 32


def _parked_review(ref_id: int = 1, *, lane: str = "settle", eth_intent: bool = True, **over):
    """A trade row parked in needs_review_sweep with a recorded nonce-7
    sweep intent — the operator surface redrive exists for."""
    upd: dict[str, Any] = {}
    if eth_intent:
        upd["eth_tx_hash"] = ETH_HASH
        upd["release_nonce"] = 3
    row = _trade_row(ref_id, status="needs_review_sweep", **upd, **over)
    update_exchange_settlement(
        row["id"],
        "needs_review_sweep",
        escrow_out_nonce=7,
        escrow_out_tx=_sweep_blob(row["id"], lane),
        expected_statuses={"needs_review_sweep"},
    )
    fresh = get_exchange_settlement("trade", ref_id)
    assert fresh is not None
    return fresh


def _receipt(env, tx_hash: str, status: str) -> None:
    env["receipts"][tx_hash] = {"status": status, "blockNumber": "0x100"}


class TestRedriveRecovery5013:
    """#5013 AUDIT-WALLET-EXCHANGE-REDRIVE-SELF-BLOCK-1: redrive wrote the row
    straight back into the in-flight sweep status with its intent cleared —
    the monitor's serialization then counted the row itself as 'another
    sweep in flight', deferred it forever, and head-of-line blocked every
    escrow payout in BOTH lanes (shared escrow nonce space). The verb now
    returns the row to the pre-sweep status ('released'/'refund_pending')
    and the monitor's own gates sign the fresh sweep."""

    @pytest.mark.asyncio
    async def test_redrive_writes_presweep_status_not_inflight(self, exchange_env):
        exchange_env["escrow_nonce"] = 8  # nonce 7 consumed — dead intent proof passes
        _receipt(exchange_env, ETH_HASH, "0x1")
        row = _parked_review()
        rc = await _xadmin()._cmd_redrive(bridge_db, esm, esd, sellmon, _redrive_args(row["id"]))
        assert rc == 0
        fresh = get_exchange_settlement("trade", 1)
        # The pre-sweep status — never the in-flight one that self-blocks.
        assert fresh["status"] == "released"
        assert fresh["escrow_out_nonce"] is None and fresh["escrow_out_tx"] is None

    @pytest.mark.asyncio
    async def test_redriven_settle_row_sweeps_next_poll(self, exchange_env):
        """The core regression: after redrive the row must actually sweep —
        pre-fix it sat in 'settling' with no intent and never sent."""
        exchange_env["escrow_nonce"] = 8
        _receipt(exchange_env, ETH_HASH, "0x1")
        row = _parked_review()
        rc = await _xadmin()._cmd_redrive(bridge_db, esm, esd, sellmon, _redrive_args(row["id"]))
        assert rc == 0
        await esm.poll_exchange_settlements_once()
        fresh = get_exchange_settlement("trade", 1)
        assert len(exchange_env["ait_sends"]) == 1
        send = exchange_env["ait_sends"][0]
        # Settle leg 1: amount → buyer, fresh nonce, row in flight.
        assert send["to"].lower() == BUYER_AIT.lower()
        assert fresh["status"] == "settling"
        assert fresh["escrow_out_nonce"] == 8

    @pytest.mark.asyncio
    async def test_redriven_row_does_not_head_of_line_block_both_lanes(self, exchange_env):
        """The incident shape: a redriven row plus open work in both lanes —
        every row must reach terminal as each intent seals (the escrow
        nonce space is shared, so one stuck row used to stop the sell
        lane too — serialization itself is correct and stays)."""
        exchange_env["escrow_nonce"] = 8
        _receipt(exchange_env, ETH_HASH, "0x1")
        row = _parked_review(1)
        # A second exchange row waiting on its refund sweep (no ETH intent —
        # nothing released, so its refund is honest).
        _trade_row(2, status="refund_pending", lock_tx_hash="0x" + "cd" * 32)
        # A sell-lane lock waiting on its refund sweep (same escrow account).
        # #5197 inversion: the refund-time ETH scan decides — the row is
        # priced so the exact scan runs and proves the harness's clean
        # chain; unpriced rows now hold (test_refund_after_eth_5197).
        insert_sell_lock(
            ait_tx_hash="0x" + "99" * 32,
            shop_ait_address=SELLER_AIT,
            shop_eth_address=SELLER_ETH,
            amount_ait=Decimal("5"),
            eth_amount=Decimal("0.00093"),
            quote_id=None,
            status="refund_pending",
            locked_height=1,
        )
        rc = await _xadmin()._cmd_redrive(bridge_db, esm, esd, sellmon, _redrive_args(row["id"]))
        assert rc == 0

        sealed = 0

        async def _step() -> None:
            nonlocal sealed
            await esm.poll_exchange_settlements_once()
            sell_row = get_sell_lock_by_ait_tx_hash("0x" + "99" * 32)
            if sell_row is not None and sell_row["status"] in ("refund_pending", "queued_fee_refund", "refunding"):
                await sellmon._process_sell_lock(sellmon._sell_config(), sell_row)
            # Seal every broadcast not yet on chain — the scan-side view the
            # resolver matches (sender/nonce/recipient/value/exs_ref).
            while sealed < len(exchange_env["ait_sends"]):
                send = exchange_env["ait_sends"][sealed]
                exchange_env["transfers"].append(
                    {
                        "tx_hash": "0xseal" + str(sealed),
                        "sender": exchange_env["escrow"],
                        "recipient": send["to"],
                        "value": send["amount"],
                        "block_height": 900,
                        "status": "confirmed",
                        "nonce": send["nonce"],
                        "payload": send["payload"],
                    }
                )
                exchange_env["escrow_nonce"] = int(send["nonce"]) + 1
                sealed += 1

        for _ in range(10):
            await _step()
        # Pre-fix nothing ever sent (the redriven row self-blocked and
        # head-of-line blocked the rest). Post-fix every row walked its
        # lane to terminal, in serialization order.
        assert len(exchange_env["ait_sends"]) >= 4  # settle legs 1+2, exchange refund, sell refund
        assert get_exchange_settlement("trade", 1)["status"] == "settled"
        assert get_exchange_settlement("trade", 2)["status"] == "refunded"
        assert get_sell_lock_by_ait_tx_hash("0x" + "99" * 32)["status"] in ("refunding", "refunded", "queued_fee_refund")
        recipients = [t["to"].lower() for t in exchange_env["ait_sends"]]
        assert BUYER_AIT.lower() in recipients  # redriven settle leg 1
        assert TEST_TREASURY.lower() in recipients  # settle leg 2 fee
        assert recipients.count(SELLER_AIT.lower()) >= 2  # both refunds

    @pytest.mark.asyncio
    async def test_half_paid_settle_redrive_sends_fee_only(self, exchange_env):
        """Auditor-requested pin (comment 149958): leg 1 already paid —
        settle_ait_tx_hash recorded — the redriven row must sweep ONLY the
        fee leg to the treasury, never the buyer amount again."""
        exchange_env["escrow_nonce"] = 8
        _receipt(exchange_env, ETH_HASH, "0x1")
        row = _parked_review(1, settle_ait_tx_hash="0x" + "1a" * 32)
        rc = await _xadmin()._cmd_redrive(bridge_db, esm, esd, sellmon, _redrive_args(row["id"]))
        assert rc == 0
        await esm.poll_exchange_settlements_once()
        assert len(exchange_env["ait_sends"]) == 1
        send = exchange_env["ait_sends"][0]
        assert send["to"].lower() == TEST_TREASURY.lower()
        assert Decimal(str(send["amount"])) / 36_000_000 == Decimal("0.05")
        assert all(t["to"].lower() != BUYER_AIT.lower() for t in exchange_env["ait_sends"])

    @pytest.mark.asyncio
    async def test_redrive_refund_lane_sweeps_to_seller(self, exchange_env):
        """Refund-lane control: no ETH release was ever recorded on this
        row, so nothing can have been paid — the redriven refund sweeps."""
        exchange_env["escrow_nonce"] = 8
        row = _parked_review(1, lane="refund", eth_intent=False)
        rc = await _xadmin()._cmd_redrive(bridge_db, esm, esd, sellmon, _redrive_args(row["id"], lane="refund"))
        assert rc == 0
        assert get_exchange_settlement("trade", 1)["status"] == "refund_pending"
        await esm.poll_exchange_settlements_once()
        assert len(exchange_env["ait_sends"]) == 1
        assert exchange_env["ait_sends"][0]["to"].lower() == SELLER_AIT.lower()

    @pytest.mark.asyncio
    async def test_order_refund_redrive_sweeps(self, exchange_env):
        """order_refund rows have no ETH leg — redrive infers the refund
        lane from kind and the fresh sweep goes out next poll."""
        exchange_env["escrow_nonce"] = 8
        sid = insert_exchange_settlement(
            "order_refund",
            -5013,
            seller_address=SELLER_AIT,
            amount_ait=Decimal("10"),
            lock_tx_hash="0x" + "ab" * 32,
        )
        assert sid
        update_exchange_settlement(
            sid,
            "needs_review_sweep",
            escrow_out_nonce=7,
            escrow_out_tx=_sweep_blob(sid, "refund"),
            expected_statuses={"locked"},
        )
        rc = await _xadmin()._cmd_redrive(bridge_db, esm, esd, sellmon, _redrive_args(sid))
        assert rc == 0
        await esm.poll_exchange_settlements_once()
        assert len(exchange_env["ait_sends"]) == 1
        assert exchange_env["ait_sends"][0]["to"].lower() == SELLER_AIT.lower()


class TestMirrorWatermark5013:
    """#5013: redrive regresses the ledger to released/refund_pending — states
    the mirror necessarily passed through on its way to needs_review_sweep.
    The mirror is a high-watermark of trade progress: the regression is a
    no-op (no backward re-paint, no divergence error), and the forward walk
    resumes when the machine re-advances the row."""

    @pytest.mark.asyncio
    async def test_regressed_released_is_watermark_noop(self, exchange_env, caplog):
        cfg = _cfg(exchange_env)
        tid = _insert_trade(exchange_env, settlement_state="needs_review_sweep")
        sid = insert_exchange_settlement("trade", tid, amount_ait=Decimal("10"), eth_amount=Decimal("0.01"))
        update_exchange_settlement(sid, "released")
        with caplog.at_level(logging.ERROR):
            await esm._mirror_pass(cfg)
        posts = [p for p in exchange_env["posts"] if p["event"] == "trade_state"]
        assert posts == []  # no backward re-paint
        assert not [r for r in caplog.records if "diverged" in str(r.message)]  # no false divergence alarm

    @pytest.mark.asyncio
    async def test_regressed_refund_pending_is_watermark_noop(self, exchange_env, caplog):
        cfg = _cfg(exchange_env)
        tid = _insert_trade(exchange_env, settlement_state="needs_review_sweep")
        sid = insert_exchange_settlement("trade", tid, amount_ait=Decimal("10"), eth_amount=Decimal("0.01"))
        update_exchange_settlement(sid, "refund_pending")
        with caplog.at_level(logging.ERROR):
            await esm._mirror_pass(cfg)
        posts = [p for p in exchange_env["posts"] if p["event"] == "trade_state"]
        assert posts == []
        assert not [r for r in caplog.records if "diverged" in str(r.message)]

    @pytest.mark.asyncio
    async def test_forward_walk_resumes_from_watermark(self, exchange_env):
        """After the redriven row re-advances, the mirror catches up from
        its watermark position — needs_review_sweep -> settling is the
        canonical resume edge."""
        cfg = _cfg(exchange_env)
        tid = _insert_trade(exchange_env, settlement_state="needs_review_sweep")
        sid = insert_exchange_settlement("trade", tid, amount_ait=Decimal("10"), eth_amount=Decimal("0.01"))
        update_exchange_settlement(sid, "released")
        await esm._mirror_pass(cfg)  # watermark no-op; sync mark written for 'released'
        assert [p for p in exchange_env["posts"] if p["event"] == "trade_state"] == []
        # The machine re-drives: released -> settling. The pass must pick the
        # row up again (the 'released' sync mark no longer matches) and replay.
        update_exchange_settlement(sid, "settling", escrow_out_nonce=3, escrow_out_tx="{}")
        await esm._mirror_pass(cfg)
        states = [p["state"] for p in exchange_env["posts"] if p["event"] == "trade_state"]
        assert states == ["settling"]

    @pytest.mark.asyncio
    async def test_genuine_divergence_still_refuses(self, exchange_env, caplog):
        """Guard against over-watering: a cross-lane scramble (mirror
        refunding, ledger settling) is NOT a canonical regression — the
        divergence error must still fire."""
        cfg = _cfg(exchange_env)
        tid = _insert_trade(exchange_env, settlement_state="refunding")
        sid = insert_exchange_settlement("trade", tid, amount_ait=Decimal("10"), eth_amount=Decimal("0.01"))
        update_exchange_settlement(sid, "settling")
        with caplog.at_level(logging.ERROR):
            await esm._mirror_pass(cfg)
        assert [p for p in exchange_env["posts"] if p["event"] == "trade_state"] == []
        assert any("diverged" in str(r.message) for r in caplog.records)


class TestRefundAfterEthPaidGuard5014:
    """#5014 AUDIT-WALLET-ADMIN-REFUND-AFTER-ETH-PAID-1: a refund target must
    be refused unless the recorded ETH release is proven never sent —
    in the admin verb AND again in the refund sweep path itself."""

    @pytest.mark.asyncio
    async def test_redrive_refund_refused_when_release_sent(self, exchange_env):
        exchange_env["escrow_nonce"] = 8
        _receipt(exchange_env, ETH_HASH, "0x1")  # deep confirmed receipt — the ETH was paid
        row = _parked_review(1, lane="refund")
        rc = await _xadmin()._cmd_redrive(bridge_db, esm, esd, sellmon, _redrive_args(row["id"], lane="refund"))
        assert rc == 1
        fresh = get_exchange_settlement("trade", 1)
        assert fresh["status"] == "needs_review_sweep"  # untouched
        assert exchange_env["ait_sends"] == []

    @pytest.mark.asyncio
    async def test_redrive_refund_refused_when_release_unknown(self, exchange_env):
        exchange_env["escrow_nonce"] = 8
        # No receipt at all — outcome undecidable; refund must refuse.
        row = _parked_review(1, lane="refund")
        rc = await _xadmin()._cmd_redrive(bridge_db, esm, esd, sellmon, _redrive_args(row["id"], lane="refund"))
        assert rc == 1
        assert get_exchange_settlement("trade", 1)["status"] == "needs_review_sweep"

    @pytest.mark.asyncio
    async def test_redrive_refund_accepted_when_release_proven_not_sent(self, exchange_env):
        exchange_env["escrow_nonce"] = 8
        _receipt(exchange_env, ETH_HASH, "0x0")  # buried reverted receipt — ETH provably never moved
        row = _parked_review(1, lane="refund")
        rc = await _xadmin()._cmd_redrive(bridge_db, esm, esd, sellmon, _redrive_args(row["id"], lane="refund"))
        assert rc == 0
        assert get_exchange_settlement("trade", 1)["status"] == "refund_pending"
        await esm.poll_exchange_settlements_once()
        assert len(exchange_env["ait_sends"]) == 1
        assert exchange_env["ait_sends"][0]["to"].lower() == SELLER_AIT.lower()

    @pytest.mark.asyncio
    async def test_redrive_settle_lane_still_accepted_when_release_sent(self, exchange_env):
        """The correct lane when the ETH was paid is settle — the guard
        must not block it."""
        exchange_env["escrow_nonce"] = 8
        _receipt(exchange_env, ETH_HASH, "0x1")
        row = _parked_review(1)
        rc = await _xadmin()._cmd_redrive(bridge_db, esm, esd, sellmon, _redrive_args(row["id"], lane="settle"))
        assert rc == 0
        assert get_exchange_settlement("trade", 1)["status"] == "released"

    @pytest.mark.asyncio
    async def test_refund_sweep_rechecks_release_sent(self, exchange_env):
        """The runtime net: a row already sitting in refund_pending (raced
        or legacy write) whose ETH release proves SENT must not sweep AIT
        back to the seller — the settle lane owns the row instead."""
        _receipt(exchange_env, ETH_HASH, "0x1")
        _trade_row(1, status="refund_pending", eth_tx_hash=ETH_HASH, release_nonce=3)
        for _ in range(4):
            await esm.poll_exchange_settlements_once()
        recipients = [t["to"].lower() for t in exchange_env["ait_sends"]]
        # Never a refund to the seller; the machine re-verifies and the
        # settle lane takes over (buyer leg is the honest resolution).
        assert SELLER_AIT.lower() not in recipients

    @pytest.mark.asyncio
    async def test_refund_sweep_rechecks_release_unknown(self, exchange_env):
        """Undecidable outcome — no refund may sign while the release
        cannot be proven absent."""
        _trade_row(1, status="refund_pending", eth_tx_hash=ETH_HASH, release_nonce=3)
        for _ in range(3):
            await esm.poll_exchange_settlements_once()
        assert exchange_env["ait_sends"] == []
        fresh = get_exchange_settlement("trade", 1)
        assert fresh["status"] not in ("refunding", "refunded")

    @pytest.mark.asyncio
    async def test_refund_sweep_proceeds_when_release_proven_not_sent(self, exchange_env):
        """Control: proven not-sent — the refund path still pays the seller."""
        _receipt(exchange_env, ETH_HASH, "0x0")
        _trade_row(1, status="refund_pending", eth_tx_hash=ETH_HASH, release_nonce=3)
        await esm.poll_exchange_settlements_once()
        assert len(exchange_env["ait_sends"]) == 1
        assert exchange_env["ait_sends"][0]["to"].lower() == SELLER_AIT.lower()
