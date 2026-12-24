"""Tests for the escrowed AIT->ETH sell monitor (ETH-10 phase 1).

Covers:
- quote expiry + requote, orphan locks, double-submit dedupe
- reserve/cap enforcement from persisted rows across restarts
- stale-price parking, ETH-sent-then-DB-fail resume (ETH-9 case)
- refund failure -> failed with no second refund, deadline refund
- idempotent settle after restart, disabled-without-config, route validation
"""

from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from fastapi import HTTPException

from aitbc.security.encryption import encrypt_value

from wallet_app.bridge import bridge_routes, bridge_withdraw_monitor as wdm
from wallet_app.bridge import sell_escrow_monitor as sellmon
from wallet_app.bridge import sell_escrow_settlement as ses
from wallet_app.bridge.bridge_db import (
    _SELL_OPEN_STATUSES,
    count_open_sell_quotes,
    get_sell_eth_committed_since,
    get_sell_lock_by_ait_tx_hash,
    get_sell_lock_by_quote_id,
    get_sell_pending_eth_reserve,
    get_sell_quote,
    init_db,
    insert_monitor_mark,
    insert_sell_lock,
    insert_sell_quote,
    insert_sell_quote_capped,
    purge_old_sell_quotes,
    update_sell_lock_status,
    update_sell_quote_status,
)

# Throwaway test keys — generated constants, never real material.
TEST_ETH_PRIVATE_KEY = "0x" + "11" * 32
TEST_ETH_ADDRESS = "0x19E7E376E7C213B7E7e7e46cc70A5dD086DAff2A"
TEST_ESCROW_KEY = "0x" + "22" * 32
_ESCROW_PASSWORD = "test-escrow-pass"
TEST_TREASURY = "0x3333333333333333333333333333333333333333"
SHOP_AIT = "0x4444444444444444444444444444444444444444"
SHOP_ETH = "0x5555555555555555555555555555555555555555"


def _escrow_address() -> str:
    from eth_keys import keys as eth_keys

    return eth_keys.PrivateKey(bytes.fromhex("22" * 32)).public_key.to_checksum_address()


def _fresh_feed(usd: Decimal = Decimal("3000")) -> dict[str, Any]:
    return {
        "usd": usd,
        "eur": Decimal("2800"),
        "feed_age_seconds": 10.0,
        "feed_source": "oracle",
    }


def _eth_rpc_stub(
    receipts: dict[str, Any] | None = None,
    nonces: dict[str, int] | None = None,
    block: int = 500,
    txs: dict[str, Any] | None = None,
    estimate: int = 21_000,
    blocks: dict[int, Any] | None = None,
    block_fetch_errors: bool = False,
):
    """Dispatch wdm._eth_rpc calls used by the release-outcome checks.

    ``receipts``/``nonces`` may be mutable dicts owned by the test — rows
    can gain a chain outcome between polls. ``estimate`` feeds
    eth_estimateGas (ETH-14: release gas is estimated, not static).
    #5092: ``eth_getBlockByNumber`` serves realistically timestamped EMPTY
    blocks by default — a clean chain the first-release restore scan walks
    honestly in every release drive. ``blocks`` scripts evidence per
    height; ``block_fetch_errors`` simulates mid-scan rpc failure.
    """
    receipts = receipts if receipts is not None else {}
    txs = txs or {}
    nonces = nonces if nonces is not None else {"latest": 0, "pending": 0}
    blocks = blocks if blocks is not None else {}

    async def _stub(method: str, params: list[Any]) -> Any:
        if method == "eth_getTransactionReceipt":
            return receipts.get(params[0])
        if method == "eth_getTransactionByHash":
            return txs.get(params[0])
        if method == "eth_blockNumber":
            return hex(block)
        if method == "eth_getTransactionCount":
            return hex(nonces.get(params[1], 0))
        if method == "eth_estimateGas":
            return hex(estimate)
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


def _canonical_tx_view(state: dict, tx_hash: str) -> dict | None:
    """#2889 canonical recheck stub: default = the chain agrees with the
    ledger row (sealed 'confirmed' at the recorded position).
    ``state["canonical_txs"][hash]`` overrides per-test — set to None for a
    reorged-out tx, a dict for a re-sealed/mempool view. #2891: hashes that
    are not sell-lock rows (escrow sweep outflows) default to a canonically
    sealed tx at a deep height — the depth-0 transfers view and the
    canonical view agree unless overridden."""
    canon = state.setdefault("canonical_txs", {})
    if tx_hash in canon:
        return canon[tx_hash]
    row = get_sell_lock_by_ait_tx_hash(tx_hash)
    if row is None:
        return {
            "tx_hash": tx_hash,
            "status": "confirmed",
            "block_height": 1,
            "block_hash": None,
        }
    return {
        "tx_hash": tx_hash,
        "status": "confirmed",
        "block_height": row.get("locked_height") or 1,
        "block_hash": row.get("lock_block_hash"),
    }


async def _no_seal_block(height: int):
    return None


async def _default_seal_block(height: int):
    # #5092: the first-release restore scan reads the lock block's
    # timestamp as its chain-truth horizon — a dead default would
    # deadlock every release in inconclusive retry. The realistic
    # default: the block exists (the lock is sealed in it) with a
    # current timestamp. Tests pinning the #3360 processing-clock
    # fallback override with the None stub per-test; tests pinning
    # seal-time arithmetic override with explicit fixtures as before.
    from datetime import UTC, datetime

    return {"height": height, "hash": "0x" + "bb" * 32, "timestamp": datetime.now(UTC).isoformat()}


def _install_chain_stubs(monkeypatch: pytest.MonkeyPatch, state: dict) -> None:
    """All chain + ETH RPC stubs for ``sell_env`` — extracted so the fixture
    stays under the complexity ratchet."""

    async def _coro(value):
        return value

    monkeypatch.setattr(wdm, "_eth_balance", lambda address: _coro(Decimal("0.1")))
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
        state.setdefault("scan_limits", []).append(limit)
        return list(state.get("transfers", []))

    async def _no_escrow_below(address: str, before_id: int) -> list[dict]:
        return []

    async def _height() -> int:
        return int(state["chain_height"])

    async def _fetch_tx(tx_hash: str) -> dict | None:
        return _canonical_tx_view(state, tx_hash)

    monkeypatch.setattr(wdm, "_broadcast_release_tx", _broadcast)
    monkeypatch.setattr(sellmon, "_broadcast_ait_tx", _ait_broadcast)
    monkeypatch.setattr(sellmon, "_account_view", _account_view)

    monkeypatch.setattr(sellmon, "_fetch_transfers_page", _escrow_scan_page_stub(state))
    monkeypatch.setattr(sellmon, "_fetch_escrow_below", _no_escrow_below)
    monkeypatch.setattr(sellmon, "_fetch_tx_by_hash", _fetch_tx)
    monkeypatch.setattr(sellmon, "_chain_height", _height)
    # #3350: loop-liveness state is process-global — each test starts
    # unknown so a dead loop in one test cannot leak a 503 into the gate.
    sellmon._sell_monitor_state.update({"alive": None, "last_poll_at": None})
    # #3347: the repeated-absence counter is module state — a verdict
    # earned in one test must not leak into the next.
    ses._inbound_absent_counts.clear()
    monkeypatch.setattr(sellmon, "get_eth_prices_fresh", lambda: _coro(_fresh_feed()))
    monkeypatch.setattr(sellmon, "_db_initialized", False)

    # #3360: the seal-time block read is a new RPC seam — never leave it
    # unstubbed: an httpx call to the "localhost:0" dead URL is NOT dead on
    # live nodes (httpx treats port 0 as falsy and connects to port 80,
    # which proxies the real chain RPC there). The #3360 pins override
    # per-test with explicit block fixtures.
    monkeypatch.setattr(ses, "_fetch_block_by_height", _default_seal_block)
    # #5092: the intake's restore-window check reads the lock block through
    # the monitor's own copy — the settlement copy above is a delegate that
    # per-test overrides replace, so both copies need the realistic default.
    monkeypatch.setattr(sellmon, "_fetch_block_by_height", _default_seal_block)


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


@pytest.fixture
def sell_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Sell-monitor environment: tmp DB, escrow/signer/treasury configured,
    all chain + ETH RPC calls stubbed at the module seams."""
    db_path = tmp_path / "bridge.db"
    escrow = _escrow_address()

    # Throwaway escrow key slot: ops-signer wallet format with the key
    # credential-sealed (#3358 refuses plaintext) + 0600, password via
    # CREDENTIALS_DIRECTORY.
    wallet_file = tmp_path / "escrow.json"
    wallet_file.write_text(json.dumps({"address": escrow, "private_key": encrypt_value(TEST_ESCROW_KEY, _ESCROW_PASSWORD)}))
    wallet_file.chmod(0o600)
    cred_dir = tmp_path / "creds"
    cred_dir.mkdir()
    (cred_dir / "sell-escrow-pass").write_text(_ESCROW_PASSWORD + "\n")

    monkeypatch.setenv("AIT_SELL_ESCROW", escrow)
    monkeypatch.setenv("SELL_ESCROW_WALLET_PATH", str(wallet_file))
    monkeypatch.delenv("SELL_ESCROW_CREDENTIAL_FILE", raising=False)
    monkeypatch.setenv("CREDENTIALS_DIRECTORY", str(cred_dir))
    monkeypatch.setenv("SELL_TREASURY_ADDRESS", TEST_TREASURY)
    monkeypatch.setenv("SELL_ESCROW_ENABLED", "true")
    # #3336: release lanes are hub-only — tests play the hub role.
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
    # No static gas override — the release path must estimate (ETH-14).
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

    with patch("wallet_app.bridge.bridge_db.DB_PATH", str(db_path)):
        init_db()
        state["escrow"] = escrow
        yield state


def _insert_quote(expired: bool = False, ait_amount: Decimal = Decimal("10")) -> str:
    """Insert a live (or expired) quote at a consistent rate and return its id.

    fee = 0.5% of gross; eth_amount = net * 0.28 / 3000 — matching what
    apply_bridge_fee + the feed constants produce.
    """
    fee_ait = (ait_amount * Decimal("0.005")).quantize(Decimal("0.000001"))
    net_ait = ait_amount - fee_ait
    eth_amount = (net_ait * Decimal("0.28") / Decimal("3000")).quantize(Decimal("0.00000001"))
    expires = datetime.now(UTC) + (timedelta(seconds=-60) if expired else timedelta(seconds=900))
    return insert_sell_quote(
        shop_ait_address=SHOP_AIT,
        shop_eth_address=SHOP_ETH,
        ait_amount=ait_amount,
        rate_eth_usd=Decimal("3000"),
        ait_usd=Decimal("0.28"),
        fee_ait=fee_ait,
        eth_amount=eth_amount,
        expires_at=expires.isoformat(),
    )


def _lock_tx(
    quote_id: str | None,
    tx_hash: str | None = None,
    height: int = 900,
    ait: Decimal = Decimal("10"),
    sender: str = SHOP_AIT,
) -> dict:
    from aitbc.utils import ait_to_units

    return {
        "tx_hash": tx_hash or "0x" + "aa" * 32,
        "sender": sender,
        "recipient": _escrow_address(),
        "value": ait_to_units(ait),
        "payload": {"sell_quote": quote_id} if quote_id else {},
        "block_height": height,
        "nonce": 1,
        "status": "confirmed",
        "type": "TRANSFER",
    }


async def _prove_release_sent(sell_env: dict, ait_tx_hash: str) -> None:
    """Give a 'releasing' row's recorded release a deep successful receipt
    and run one poll — the ETH-14 gate: only a verified receipt may move
    the row 'released'."""
    row = get_sell_lock_by_ait_tx_hash(ait_tx_hash)
    assert row is not None and row["status"] == "releasing"
    sell_env["receipts"][row["eth_tx_hash"]] = {"status": "0x1", "blockNumber": hex(450)}
    sell_env["transfers"] = []
    await sellmon.poll_sells_once()


def _backdate_lock_release(ait_tx_hash: str, seconds: int) -> None:
    """Move a sell lock's released_at (release-intent write time) into the
    past so the absence grace no longer covers it."""
    from wallet_app.bridge import bridge_db as db

    old = (datetime.now(UTC) - timedelta(seconds=seconds)).isoformat()
    conn = db._connect_db()
    conn.execute("UPDATE bridge_sell_locks SET released_at = ? WHERE ait_tx_hash = ?", (old, ait_tx_hash))
    conn.commit()
    conn.close()


def _patch_absence_confirmed(monkeypatch: pytest.MonkeyPatch, confirmed: bool = True) -> None:
    """#3333: stub the shared second-endpoint absence proof — tests that
    exercise the proven-absent refund path confirm it explicitly."""

    async def _confirm(row):
        return confirmed

    monkeypatch.setattr(wdm, "_confirm_release_absence", _confirm)


def _sealed_sweep_tx(
    sell_ref: str,
    to: str,
    ait: Decimal,
    nonce: int,
    tx_hash: str | None = None,
    height: int = 950,
) -> dict:
    """A *sealed* escrow outbound TRANSFER as the chain scan would return it —
    carries every field _find_escrow_outflow matches on."""
    from aitbc.utils import ait_to_units

    return {
        "tx_hash": tx_hash or "0x" + "77" * 32,
        "sender": _escrow_address(),
        "recipient": to,
        "value": ait_to_units(ait),
        "payload": {"amount": ait_to_units(ait), "sell_ref": sell_ref, "reason": "x"},
        "block_height": height,
        "nonce": nonce,
        "status": "confirmed",
        "type": "TRANSFER",
    }


class TestSellDisabled:
    def test_disabled_without_escrow_env(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.delenv("AIT_SELL_ESCROW", raising=False)
        monkeypatch.delenv("SELL_TREASURY_ADDRESS", raising=False)
        monkeypatch.setenv("SELL_ESCROW_ENABLED", "true")
        monkeypatch.setattr(wdm, "BRIDGE_ENABLED", True)

        enabled, reason = sellmon.sell_config_status()
        assert not enabled
        assert "AIT_SELL_ESCROW" in reason

    @pytest.mark.asyncio
    async def test_poll_skips_when_unconfigured(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.delenv("AIT_SELL_ESCROW", raising=False)
        monkeypatch.delenv("SELL_TREASURY_ADDRESS", raising=False)
        monkeypatch.setenv("SELL_ESCROW_ENABLED", "true")
        monkeypatch.setattr(wdm, "BRIDGE_ENABLED", True)

        result = await sellmon.poll_sells_once()
        assert result["skipped"] is True

    @pytest.mark.asyncio
    async def test_flag_off_disables_everything(self, sell_env, monkeypatch):
        """SELL_ESCROW_ENABLED=false gates the whole feature even when the
        key slot and every address are configured."""
        monkeypatch.setenv("SELL_ESCROW_ENABLED", "false")
        enabled, reason = sellmon.sell_config_status()
        assert not enabled
        assert "sell escrow disabled" in reason

        result = await sellmon.poll_sells_once()
        assert result["skipped"] is True
        assert result["processed"] == 0

    @pytest.mark.asyncio
    async def test_missing_key_slot_disables(self, sell_env, monkeypatch):
        """Key slot missing/unreadable -> poll skips, never a fallback key."""
        monkeypatch.setenv("SELL_ESCROW_WALLET_PATH", "/nonexistent/escrow.json")
        result = await sellmon.poll_sells_once()
        assert result["skipped"] is True
        assert "escrow key slot" in result["reason"].lower()

    def test_invalid_cap_refuses_start(self, sell_env, monkeypatch):
        monkeypatch.setenv("SELL_MAX_ETH_PER_TX", "bogus")
        enabled, reason = sellmon.sell_config_status()
        assert not enabled
        assert "SELL_MAX_ETH_PER_TX" in reason


class TestSellRouteGateHardening:
    """SEC-18: the 503 body is a fixed string; the config detail goes to the log."""

    def test_gate_503_body_is_fixed_and_reason_logged(self, monkeypatch, caplog):
        monkeypatch.delenv("AIT_SELL_ESCROW", raising=False)
        monkeypatch.delenv("SELL_TREASURY_ADDRESS", raising=False)
        monkeypatch.setenv("SELL_ESCROW_ENABLED", "true")
        monkeypatch.setattr(wdm, "BRIDGE_ENABLED", True)

        with caplog.at_level(logging.WARNING, logger="wallet_app.bridge.bridge_routes"):
            with pytest.raises(HTTPException) as excinfo:
                bridge_routes._sell_gate()
        assert excinfo.value.status_code == 503
        assert excinfo.value.detail == "Sell escrow disabled"
        assert "AIT_SELL_ESCROW" not in excinfo.value.detail
        assert "AIT_SELL_ESCROW" in caplog.text

    @pytest.mark.asyncio
    async def test_quote_config_error_503_body_is_fixed_and_logged(self, monkeypatch, caplog):
        def _boom():
            raise ValueError("AIT_SELL_ESCROW (escrow address) not configured")

        monkeypatch.setattr(sellmon, "sell_config_status", lambda: (True, ""))
        monkeypatch.setattr(sellmon, "_sell_config", _boom)
        monkeypatch.setattr(
            bridge_routes,
            "_validate_sell_quote_params",
            lambda body: (Decimal("1"), TEST_ETH_ADDRESS, SHOP_AIT),
        )
        with caplog.at_level(logging.WARNING, logger="wallet_app.bridge.bridge_routes"):
            with pytest.raises(HTTPException) as excinfo:
                await bridge_routes.bridge_sell_quote({}, None, None)
        assert excinfo.value.status_code == 503
        assert excinfo.value.detail == "Sell escrow disabled"
        assert "AIT_SELL_ESCROW" not in excinfo.value.detail
        assert "AIT_SELL_ESCROW" in caplog.text

    @pytest.mark.asyncio
    async def test_poll_skip_503_body_is_fixed_and_reason_logged(self, monkeypatch, caplog):
        async def _skipped_poll():
            return {"skipped": True, "reason": "ETH_WALLET_ADDRESS not set"}

        monkeypatch.setattr(bridge_routes, "poll_once", _skipped_poll)
        with caplog.at_level(logging.WARNING, logger="wallet_app.bridge.bridge_routes"):
            with pytest.raises(HTTPException) as excinfo:
                await bridge_routes.trigger_bridge_poll(None)
        assert excinfo.value.status_code == 503
        assert excinfo.value.detail == "Bridge poll skipped"
        assert "ETH_WALLET_ADDRESS" not in excinfo.value.detail
        assert "ETH_WALLET_ADDRESS" in caplog.text


class TestQuoteAndLockMatching:
    @pytest.mark.asyncio
    async def test_lock_with_live_quote_releases(self, sell_env):
        quote_id = _insert_quote()
        sell_env["transfers"] = [_lock_tx(quote_id)]

        result = await sellmon.poll_sells_once()
        assert result["recorded"] == 1
        assert len(sell_env["eth_sends"]) == 1

        # ETH-14: broadcast alone leaves the row 'releasing'.
        row = get_sell_lock_by_ait_tx_hash("0x" + "aa" * 32)
        assert row["status"] == "releasing"
        assert row["quote_id"] == quote_id
        assert row["eth_tx_hash"]
        assert row["release_nonce"] == 7
        assert get_sell_quote(quote_id)["status"] == "locked"

        # A verified status-1 receipt at depth moves it 'released'.
        await _prove_release_sent(sell_env, "0x" + "aa" * 32)
        row = get_sell_lock_by_ait_tx_hash("0x" + "aa" * 32)
        assert row["status"] == "released"

    @pytest.mark.asyncio
    async def test_shallow_lock_waits_for_seal_depth(self, sell_env):
        """#1269: a lock sealed fewer than SELL_SEAL_DEPTH blocks below head is
        recorded but nothing is spent — no ETH send, no status change; the row
        stays 'locked' and releases once deep enough."""
        quote_id = _insert_quote()
        # chain_height fixture = 1000; height=998 -> depth 2 < default 3.
        sell_env["transfers"] = [_lock_tx(quote_id, height=998)]

        result = await sellmon.poll_sells_once()
        assert result["recorded"] == 1
        assert sell_env["eth_sends"] == []
        row = get_sell_lock_by_ait_tx_hash("0x" + "aa" * 32)
        assert row["status"] == "locked"
        assert row["eth_tx_hash"] is None

        # Three more blocks bury the lock -> next poll releases.
        sell_env["chain_height"] = 1003
        sell_env["transfers"] = []
        await sellmon.poll_sells_once()
        assert len(sell_env["eth_sends"]) == 1
        row = get_sell_lock_by_ait_tx_hash("0x" + "aa" * 32)
        assert row["status"] == "releasing"

    @pytest.mark.asyncio
    async def test_lock_on_expired_quote_requotes(self, sell_env, monkeypatch):
        quote_id = _insert_quote(expired=True)
        sell_env["transfers"] = [_lock_tx(quote_id)]

        # #3360: expiry is judged at seal time — pin the seal AFTER the
        # quote's expiry so the requote fires via the primary seal-time
        # path end-to-end, not the unprovable-seal processing-clock
        # fallback the sell_env default provides.
        seal_ts = datetime.now(UTC).isoformat()

        async def _block(height):
            return {"height": height, "hash": "0x" + "bb" * 32, "timestamp": seal_ts}

        monkeypatch.setattr(ses, "_fetch_block_by_height", _block)
        result = await sellmon.poll_sells_once()
        assert result["recorded"] == 1
        row = get_sell_lock_by_ait_tx_hash("0x" + "aa" * 32)
        assert row["requoted"] == 1
        assert row["eth_amount"] is not None
        assert row["status"] == "releasing"
        assert get_sell_quote(quote_id)["status"] == "expired"

        await _prove_release_sent(sell_env, "0x" + "aa" * 32)
        assert get_sell_lock_by_ait_tx_hash("0x" + "aa" * 32)["status"] == "released"

    @pytest.mark.asyncio
    async def test_lock_sealed_before_expiry_keeps_quote_rate(self, sell_env, monkeypatch):
        """#3360 e2e: a lock sealed before expires_at honors the quoted
        rate however late processing runs — no requote, release proceeds."""
        quote_id = _insert_quote(expired=True)
        sell_env["transfers"] = [_lock_tx(quote_id)]

        # Sealed 2h ago — before the quote's 60s-past expiry.
        seal_ts = (datetime.now(UTC) - timedelta(hours=2)).isoformat()

        async def _block(height):
            return {"height": height, "hash": "0x" + "bb" * 32, "timestamp": seal_ts}

        monkeypatch.setattr(ses, "_fetch_block_by_height", _block)
        result = await sellmon.poll_sells_once()
        assert result["recorded"] == 1
        row = get_sell_lock_by_ait_tx_hash("0x" + "aa" * 32)
        assert not row["requoted"]
        assert row["eth_amount"] is not None
        assert row["status"] == "releasing"
        assert get_sell_quote(quote_id)["status"] == "locked"

        await _prove_release_sent(sell_env, "0x" + "aa" * 32)
        assert get_sell_lock_by_ait_tx_hash("0x" + "aa" * 32)["status"] == "released"

    @pytest.mark.asyncio
    async def test_expired_quote_stale_feed_parks(self, sell_env, monkeypatch):
        quote_id = _insert_quote(expired=True)
        sell_env["transfers"] = [_lock_tx(quote_id)]

        async def _stale():
            return None

        monkeypatch.setattr(sellmon, "get_eth_prices_fresh", _stale)
        await sellmon.poll_sells_once()
        row = get_sell_lock_by_ait_tx_hash("0x" + "aa" * 32)
        assert row["status"] == "stale_price"
        assert len(sell_env["eth_sends"]) == 0

    @pytest.mark.asyncio
    async def test_lock_without_quote_is_orphan_then_refunded(self, sell_env):
        sell_env["transfers"] = [_lock_tx(None, tx_hash="0x" + "bb" * 32, height=100)]
        sell_env["chain_height"] = 100  # inside the orphan window

        await sellmon.poll_sells_once()
        row = get_sell_lock_by_ait_tx_hash("0x" + "bb" * 32)
        assert row["status"] == "orphaned"
        assert not sell_env["ait_sends"]

        sell_env["transfers"] = []
        sell_env["chain_height"] = 300  # 200 blocks > SELL_LOCK_ORPHAN_BLOCKS=150
        await sellmon.poll_sells_once()
        row = get_sell_lock_by_ait_tx_hash("0x" + "bb" * 32)
        # Refund broadcast happened, but the row is in-flight until the
        # outflow is found *sealed* — broadcast alone never finalizes.
        assert row["status"] == "refunding"
        assert len(sell_env["ait_sends"]) == 1
        assert sell_env["ait_sends"][0]["to"] == SHOP_AIT

        # Seal the outflow; the next poll credits it by strict match.
        sell_env["transfers"] = [_sealed_sweep_tx(sell_ref="0x" + "bb" * 32, to=SHOP_AIT, ait=Decimal("10"), nonce=0)]
        sell_env["escrow_nonce"] = 1
        await sellmon.poll_sells_once()
        row = get_sell_lock_by_ait_tx_hash("0x" + "bb" * 32)
        assert row["status"] == "refunded"
        assert row["refund_tx_hash"] == "0x" + "77" * 32

    @pytest.mark.asyncio
    async def test_dust_orphan_lock_parks_below_fee_no_sweep(self, sell_env):
        """#2890/AUDIT-MONEY-60: a zero/dust-value lock must not trigger a
        refund sweep that spends the 0.01 AIT sweep fee — it parks terminal
        'below_fee' for operator review instead of draining the float."""
        sell_env["transfers"] = [_lock_tx(None, tx_hash="0x" + "be" * 32, height=100, ait=Decimal("0"))]
        sell_env["chain_height"] = 100

        await sellmon.poll_sells_once()
        assert get_sell_lock_by_ait_tx_hash("0x" + "be" * 32)["status"] == "orphaned"

        sell_env["transfers"] = []
        sell_env["chain_height"] = 300  # past SELL_LOCK_ORPHAN_BLOCKS
        await sellmon.poll_sells_once()
        row = get_sell_lock_by_ait_tx_hash("0x" + "be" * 32)
        assert row["status"] == "below_fee"
        assert "sweep fee" in (row["error"] or "")
        assert not sell_env["ait_sends"]

        # Terminal: the open-status worklist never revisits it.
        await sellmon.poll_sells_once()
        assert get_sell_lock_by_ait_tx_hash("0x" + "be" * 32)["status"] == "below_fee"
        assert not sell_env["ait_sends"]

    @pytest.mark.asyncio
    async def test_lock_at_fee_boundary_parks_below_fee(self, sell_env):
        """#2890: amount == sweep fee is still uneconomic (returns X, spends
        X + fee) — the <= bound parks it too."""
        sell_env["transfers"] = [_lock_tx(None, tx_hash="0x" + "bf" * 32, height=100, ait=Decimal("0.01"))]
        sell_env["chain_height"] = 300

        await sellmon.poll_sells_once()
        await sellmon.poll_sells_once()
        row = get_sell_lock_by_ait_tx_hash("0x" + "bf" * 32)
        assert row["status"] == "below_fee"
        assert not sell_env["ait_sends"]

    @pytest.mark.asyncio
    async def test_lock_above_fee_still_refunded(self, sell_env):
        """#2890 guard is bounded: a lock worth more than the sweep fee still
        gets its orphan refund."""
        sell_env["transfers"] = [_lock_tx(None, tx_hash="0x" + "c0" * 32, height=100, ait=Decimal("0.02"))]
        sell_env["chain_height"] = 100
        await sellmon.poll_sells_once()

        sell_env["transfers"] = []
        sell_env["chain_height"] = 300
        await sellmon.poll_sells_once()
        row = get_sell_lock_by_ait_tx_hash("0x" + "c0" * 32)
        assert row["status"] == "refunding"
        assert len(sell_env["ait_sends"]) == 1

    @pytest.mark.asyncio
    async def test_lock_sender_mismatch_orphans_and_refunds_sender(self, sell_env):
        """A lock paying into a live quote id but sent by a DIFFERENT address
        than the quote's shop_ait_address is orphan-refunded — to the actual
        sender, never releasing against somebody else's quote."""
        other = "0x6666666666666666666666666666666666666666"
        quote_id = _insert_quote()
        sell_env["transfers"] = [_lock_tx(quote_id, tx_hash="0x" + "bc" * 32, height=100, sender=other)]
        sell_env["chain_height"] = 100

        await sellmon.poll_sells_once()
        row = get_sell_lock_by_ait_tx_hash("0x" + "bc" * 32)
        assert row["status"] == "orphaned"
        assert "does not match" in (row["error"] or "")
        assert row["shop_ait_address"] == other  # refund target is the real sender
        assert not sell_env["eth_sends"]
        # The quote was NOT consumed by the foreign lock.
        assert get_sell_quote(quote_id)["status"] == "quoted"

        sell_env["transfers"] = []
        sell_env["chain_height"] = 300
        await sellmon.poll_sells_once()
        assert get_sell_lock_by_ait_tx_hash("0x" + "bc" * 32)["status"] == "refunding"
        assert sell_env["ait_sends"][0]["to"].lower() == other.lower()

    @pytest.mark.asyncio
    async def test_funding_source_send_never_locked(self, sell_env, monkeypatch):
        """SELL_ESCROW_FUNDING_SOURCES sends are float top-ups — skipped by
        the scan so the operator's seed cannot be orphan-refunded back."""
        monkeypatch.setenv("SELL_ESCROW_FUNDING_SOURCES", "0x7777777777777777777777777777777777777777")
        sell_env["transfers"] = [
            _lock_tx(None, tx_hash="0x" + "bd" * 32, height=100, sender="0x7777777777777777777777777777777777777777")
        ]
        result = await sellmon.poll_sells_once()
        assert result["recorded"] == 0
        assert get_sell_lock_by_ait_tx_hash("0x" + "bd" * 32) is None

    @pytest.mark.asyncio
    async def test_double_submit_same_lock_releases_once(self, sell_env):
        quote_id = _insert_quote()
        tx = _lock_tx(quote_id)
        sell_env["transfers"] = [tx, dict(tx)]  # same tx seen twice in one scan

        await sellmon.poll_sells_once()
        await sellmon.poll_sells_once()
        row = get_sell_lock_by_ait_tx_hash("0x" + "aa" * 32)
        assert row is not None
        assert len(sell_env["eth_sends"]) == 1

    @pytest.mark.asyncio
    async def test_second_lock_on_consumed_quote_is_orphaned(self, sell_env):
        quote_id = _insert_quote()
        sell_env["transfers"] = [
            _lock_tx(quote_id, tx_hash="0x" + "aa" * 32),
            _lock_tx(quote_id, tx_hash="0x" + "cc" * 32),
        ]
        await sellmon.poll_sells_once()
        first = get_sell_lock_by_ait_tx_hash("0x" + "aa" * 32)
        second = get_sell_lock_by_ait_tx_hash("0x" + "cc" * 32)
        assert first["status"] == "releasing"
        assert second["status"] == "orphaned"
        assert len(sell_env["eth_sends"]) == 1

        await _prove_release_sent(sell_env, "0x" + "aa" * 32)
        assert get_sell_lock_by_ait_tx_hash("0x" + "aa" * 32)["status"] == "released"

    @pytest.mark.asyncio
    async def test_flag_off_marked_exchange_lock_is_never_orphaned(self, sell_env, monkeypatch):
        """#3343: with EXCHANGE_SETTLEMENT_ENABLED off the sell lane must
        still skip a lock the exchange lane ledgered — the durable
        exchange_monitor_marks row, not the env flag, decides ownership.
        Without the mark check the orphan-refund path pays the same
        escrowed AIT the exchange lane already settled."""
        monkeypatch.setenv("EXCHANGE_SETTLEMENT_ENABLED", "false")
        tx_hash = "0x" + "dd" * 32
        insert_monitor_mark(f"lock:{tx_hash}", detail=SHOP_AIT, outcome="funded")
        sell_env["transfers"] = [_lock_tx(42, tx_hash=tx_hash, height=100)]
        sell_env["chain_height"] = 100

        await sellmon.poll_sells_once()
        assert get_sell_lock_by_ait_tx_hash(tx_hash) is None
        assert not sell_env["ait_sends"]

        # Past the orphan window the lock still produces nothing — the
        # mark is durable, not a one-poll suppression.
        sell_env["transfers"] = []
        sell_env["chain_height"] = 300
        await sellmon.poll_sells_once()
        assert get_sell_lock_by_ait_tx_hash(tx_hash) is None
        assert not sell_env["ait_sends"]

    @pytest.mark.asyncio
    async def test_flag_off_unmarked_order_lock_falls_to_orphan_path(self, sell_env, monkeypatch):
        """#3343 guard: flag-off + positive order id + NO exchange mark means
        the exchange lane never claimed the lock — the existing orphan
        path still applies; the fix narrows the skip, it strands nothing."""
        monkeypatch.setenv("EXCHANGE_SETTLEMENT_ENABLED", "false")
        tx_hash = "0x" + "de" * 32
        sell_env["transfers"] = [_lock_tx(42, tx_hash=tx_hash, height=100)]
        sell_env["chain_height"] = 100

        await sellmon.poll_sells_once()
        row = get_sell_lock_by_ait_tx_hash(tx_hash)
        assert row is not None and row["status"] == "orphaned"

    @pytest.mark.asyncio
    async def test_flag_on_still_skips_unmarked_order_lock(self, sell_env, monkeypatch):
        """#3050 behavior preserved: flag on, every positive order id is
        ceded to the exchange lane whether or not a mark exists yet."""
        monkeypatch.setenv("EXCHANGE_SETTLEMENT_ENABLED", "true")
        tx_hash = "0x" + "df" * 32
        sell_env["transfers"] = [_lock_tx(42, tx_hash=tx_hash, height=100)]
        sell_env["chain_height"] = 300

        await sellmon.poll_sells_once()
        assert get_sell_lock_by_ait_tx_hash(tx_hash) is None
        assert not sell_env["ait_sends"]

    @pytest.mark.asyncio
    async def test_failed_sealed_lock_is_never_recorded(self, sell_env):
        """#1916: a TRANSFER sealed with status='failed' carries block_height
        but moved no AIT — it must not become a sell lock (a phantom lock
        would release real AIT against nothing)."""
        quote_id = _insert_quote()
        tx = _lock_tx(quote_id)
        tx["status"] = "failed"
        sell_env["transfers"] = [tx]

        result = await sellmon.poll_sells_once()
        assert result["recorded"] == 0
        assert get_sell_lock_by_ait_tx_hash(tx["tx_hash"]) is None
        assert len(sell_env["eth_sends"]) == 0


class TestCapsAndReserve:
    @pytest.mark.asyncio
    async def test_queued_reserve_queues_then_releases(self, sell_env, monkeypatch):
        async def _low(_addr):
            # #2894: the row's own eth_amount no longer counts against it —
            # 0.005 - ~0.00093 required leaves < 0.005 reserve → queues.
            return Decimal("0.005")

        monkeypatch.setattr(wdm, "_eth_balance", _low)
        quote_id = _insert_quote()
        sell_env["transfers"] = [_lock_tx(quote_id)]

        await sellmon.poll_sells_once()
        row = get_sell_lock_by_ait_tx_hash("0x" + "aa" * 32)
        assert row["status"] == "queued_reserve"
        assert not sell_env["eth_sends"]

        async def _ok(_addr):
            return Decimal("0.1")

        monkeypatch.setattr(wdm, "_eth_balance", _ok)
        sell_env["transfers"] = []
        await sellmon.poll_sells_once()
        row = get_sell_lock_by_ait_tx_hash("0x" + "aa" * 32)
        assert row["status"] == "releasing"
        assert len(sell_env["eth_sends"]) == 1

        await _prove_release_sent(sell_env, "0x" + "aa" * 32)
        assert get_sell_lock_by_ait_tx_hash("0x" + "aa" * 32)["status"] == "released"

    @pytest.mark.asyncio
    async def test_per_tx_cap_queues(self, sell_env):
        # 120 AIT nets ~0.0111 ETH at 0.28/3000 — over the 0.01 per-tx cap.
        quote_id = _insert_quote(ait_amount=Decimal("120"))
        tx = _lock_tx(quote_id, ait=Decimal("120"))
        sell_env["transfers"] = [tx]

        await sellmon.poll_sells_once()
        row = get_sell_lock_by_ait_tx_hash("0x" + "aa" * 32)
        assert row["status"] == "queued_reserve"
        assert "SELL_MAX_ETH_PER_TX" in (row["error"] or "")
        assert not sell_env["eth_sends"]

    @pytest.mark.asyncio
    async def test_daily_cap_from_persisted_rows_across_restart(self, sell_env):
        # Simulate "restarted" state: a settled sell from earlier today.
        insert_sell_lock(
            ait_tx_hash="0x" + "dd" * 32,
            shop_ait_address=SHOP_AIT,
            amount_ait=Decimal("300"),
            status="locked",
        )
        # #3352: the committed sum is hash-driven — a real release always
        # recorded eth_tx_hash with the 'releasing' intent.
        update_sell_lock_status("0x" + "dd" * 32, "released", eth_amount=Decimal("0.0295"), eth_tx_hash="0x" + "ab" * 32)
        update_sell_lock_status("0x" + "dd" * 32, "settled")

        quote_id = _insert_quote()
        sell_env["transfers"] = [_lock_tx(quote_id)]  # ~0.0009 ETH → 0.0295+0.0009 > 0.03
        await sellmon.poll_sells_once()

        row = get_sell_lock_by_ait_tx_hash("0x" + "aa" * 32)
        assert row["status"] == "queued_reserve"
        assert "daily" in (row["error"] or "")
        assert not sell_env["eth_sends"]


class TestStalePriceParking:
    @pytest.mark.asyncio
    async def test_feed_goes_stale_before_release(self, sell_env, monkeypatch):
        quote_id = _insert_quote()
        sell_env["transfers"] = [_lock_tx(quote_id)]
        sell_env["stale_next"] = True

        calls = {"n": 0}

        async def _flaky_feed():
            calls["n"] += 1
            # compute path not hit (quote still fresh); release-time check stale
            return None

        monkeypatch.setattr(sellmon, "get_eth_prices_fresh", _flaky_feed)
        await sellmon.poll_sells_once()
        row = get_sell_lock_by_ait_tx_hash("0x" + "aa" * 32)
        assert row["status"] == "stale_price"
        assert not sell_env["eth_sends"]

        # Feed recovers -> next poll releases.
        async def _fresh():
            return _fresh_feed()

        monkeypatch.setattr(sellmon, "get_eth_prices_fresh", _fresh)
        sell_env["transfers"] = []
        await sellmon.poll_sells_once()
        row = get_sell_lock_by_ait_tx_hash("0x" + "aa" * 32)
        assert row["status"] == "releasing"
        assert len(sell_env["eth_sends"]) == 1

        await _prove_release_sent(sell_env, "0x" + "aa" * 32)
        assert get_sell_lock_by_ait_tx_hash("0x" + "aa" * 32)["status"] == "released"


class TestReleaseOutcomeAndResume:
    @pytest.mark.asyncio
    async def test_eth_sent_then_db_failure_no_refund_resume_completes(self, sell_env, monkeypatch):
        """The ETH-9 case: broadcast lands, the 'released' write keeps failing —
        no refund may issue; after the DB recovers, the resume path completes
        and settles the row."""
        quote_id = _insert_quote()
        sell_env["transfers"] = [_lock_tx(quote_id)]

        real_update = sellmon.update_sell_lock_status

        def _flaky_update(ait_tx_hash, status, **kwargs):
            if status == "released":
                raise sqlite3.OperationalError("disk i/o")
            return real_update(ait_tx_hash, status, **kwargs)

        # The recorded release is provably on-chain: deep successful receipt.
        async def _eth_rpc(method: str, params: list[Any]) -> Any:
            if method == "eth_getTransactionReceipt":
                return {"status": "0x1", "blockNumber": hex(450)}
            if method == "eth_getTransactionByHash":
                return {"hash": params[0]}
            if method == "eth_blockNumber":
                return hex(460)
            if method == "eth_getTransactionCount":
                return hex(8)
            if method == "eth_estimateGas":
                return hex(21_000)
            if method == "eth_getBlockByNumber":
                # #5092: the first-release restore scan walks blocks — serve
                # the realistically timestamped empty chain (no payments).
                return _eth_block_view({}, 460, params)
            raise AssertionError(method)

        monkeypatch.setattr(wdm, "_eth_rpc", _eth_rpc)
        monkeypatch.setattr(sellmon, "update_sell_lock_status", _flaky_update)
        await sellmon.poll_sells_once()

        # ETH-14: the broadcast itself only leaves 'releasing'; the
        # 'released' write happens on the verified inflight pass — poll
        # again with the DB still failing: exhausted retries keep the row
        # open and no refund issues.
        sell_env["transfers"] = []
        await sellmon.poll_sells_once()
        row = get_sell_lock_by_ait_tx_hash("0x" + "aa" * 32)
        assert row["status"] == "releasing"
        assert row["eth_tx_hash"]
        assert not sell_env["ait_sends"]  # no refund despite the failure

        # DB recovered — real updater again; the verified receipt completes it.
        monkeypatch.setattr(sellmon, "update_sell_lock_status", real_update)
        await sellmon.poll_sells_once()
        row = get_sell_lock_by_ait_tx_hash("0x" + "aa" * 32)
        assert row["status"] == "released"

        sell_env["transfers"] = []
        await sellmon.poll_sells_once()
        row = get_sell_lock_by_ait_tx_hash("0x" + "aa" * 32)
        assert row["status"] == "settling"
        assert len(sell_env["ait_sends"]) == 1
        assert sell_env["ait_sends"][0]["to"] == TEST_TREASURY

        # The sealed outflow closes the row — one AIT leg, no refund.
        sell_env["transfers"] = [_sealed_sweep_tx(sell_ref="0x" + "aa" * 32, to=TEST_TREASURY, ait=Decimal("10"), nonce=0)]
        sell_env["escrow_nonce"] = 1
        await sellmon.poll_sells_once()
        row = get_sell_lock_by_ait_tx_hash("0x" + "aa" * 32)
        assert row["status"] == "settled"
        assert row["settle_tx_hash"] == "0x" + "77" * 32
        assert len(sell_env["ait_sends"]) == 1
        assert len(sell_env["eth_sends"]) == 1

    @pytest.mark.asyncio
    async def test_releasing_row_never_sent_refunds(self, sell_env, monkeypatch):
        quote_id = _insert_quote()
        sell_env["transfers"] = [_lock_tx(quote_id)]

        async def _broadcast_fail(raw):
            raise RuntimeError("node rejected")

        monkeypatch.setattr(wdm, "_broadcast_release_tx", _broadcast_fail)
        await sellmon.poll_sells_once()

        row = get_sell_lock_by_ait_tx_hash("0x" + "aa" * 32)
        # Absence on a just-written intent is 'unknown' inside the grace —
        # needs_review; the proven-unsent refund runs once the row is old.
        assert row["status"] == "needs_review"
        _backdate_lock_release("0x" + "aa" * 32, wdm.ETH_RELEASE_ABSENCE_GRACE_SECONDS + 60)
        _patch_absence_confirmed(monkeypatch)
        await sellmon.poll_sells_once()

        row = get_sell_lock_by_ait_tx_hash("0x" + "aa" * 32)
        # Release provably unsent -> refund_pending, refund sweep in flight.
        assert row["status"] == "refunding"
        assert len(sell_env["ait_sends"]) == 1
        assert sell_env["ait_sends"][0]["to"] == SHOP_AIT

        sell_env["transfers"] = [_sealed_sweep_tx(sell_ref="0x" + "aa" * 32, to=SHOP_AIT, ait=Decimal("10"), nonce=0)]
        sell_env["escrow_nonce"] = 1
        await sellmon.poll_sells_once()
        row = get_sell_lock_by_ait_tx_hash("0x" + "aa" * 32)
        assert row["status"] == "refunded"
        assert row["refund_tx_hash"] == "0x" + "77" * 32

    @pytest.mark.asyncio
    async def test_refund_broadcast_throw_stays_inflight_rebroadcasts_identical(self, sell_env, monkeypatch):
        """A refund broadcast that throws post-intent leaves the row
        'refunding'; the resolver re-broadcasts the *stored* blob — same
        nonce, same signature — so a retry can never double-pay."""
        quote_id = _insert_quote()
        sell_env["transfers"] = [_lock_tx(quote_id)]

        async def _broadcast_fail(raw):
            raise RuntimeError("node rejected")

        sends = {"fail_next": True}

        async def _ait_maybe_fail(tx):
            if sends["fail_next"]:
                sends["fail_next"] = False
                raise RuntimeError("rpc down")
            sell_env["ait_sends"].append(tx)
            return "0x" + "ff" * 32

        monkeypatch.setattr(wdm, "_broadcast_release_tx", _broadcast_fail)
        monkeypatch.setattr(sellmon, "_broadcast_ait_tx", _ait_maybe_fail)
        await sellmon.poll_sells_once()

        row = get_sell_lock_by_ait_tx_hash("0x" + "aa" * 32)
        # Young + absent is 'unknown' under the grace — the row parks at
        # needs_review; aging it past the window reaches the refund path.
        assert row["status"] == "needs_review"
        _backdate_lock_release("0x" + "aa" * 32, wdm.ETH_RELEASE_ABSENCE_GRACE_SECONDS + 60)
        _patch_absence_confirmed(monkeypatch)
        await sellmon.poll_sells_once()

        row = get_sell_lock_by_ait_tx_hash("0x" + "aa" * 32)
        assert row["status"] == "refunding"
        blob = json.loads(row["escrow_out_tx"])
        assert not sell_env["ait_sends"]  # the only attempt threw pre-seal

        # Next poll: resolver re-broadcasts the stored blob verbatim.
        sell_env["transfers"] = []
        await sellmon.poll_sells_once()
        assert len(sell_env["ait_sends"]) == 1
        assert sell_env["ait_sends"][0] == blob  # identical — chain dedups
        row = get_sell_lock_by_ait_tx_hash("0x" + "aa" * 32)
        assert row["status"] == "refunding"  # still in flight until sealed

        # Seal it — strict match credits the refund.
        sell_env["transfers"] = [_sealed_sweep_tx(sell_ref="0x" + "aa" * 32, to=SHOP_AIT, ait=Decimal("10"), nonce=0)]
        sell_env["escrow_nonce"] = 1
        await sellmon.poll_sells_once()
        row = get_sell_lock_by_ait_tx_hash("0x" + "aa" * 32)
        assert row["status"] == "refunded"
        assert len(sell_env["ait_sends"]) == 1  # only ever one payment blob

    @pytest.mark.asyncio
    async def test_unknown_outcome_needs_review_no_refund(self, sell_env, monkeypatch):
        quote_id = _insert_quote()
        sell_env["transfers"] = [_lock_tx(quote_id)]

        async def _broadcast_fail(raw):
            raise RuntimeError("timeout")

        monkeypatch.setattr(wdm, "_broadcast_release_tx", _broadcast_fail)
        # consumed nonce, no receipt -> unknown (ETH-9b case)
        monkeypatch.setattr(wdm, "_eth_rpc", _eth_rpc_stub(nonces={"latest": 8, "pending": 8}))
        await sellmon.poll_sells_once()

        row = get_sell_lock_by_ait_tx_hash("0x" + "aa" * 32)
        assert row["status"] == "needs_review"
        assert not sell_env["ait_sends"]

    @pytest.mark.asyncio
    async def test_absent_release_grace_unknown_then_refund(self, sell_env, monkeypatch):
        """ETH-14b: a just-broadcast release that the (lagging) RPC cannot
        see is 'unknown' inside ETH_RELEASE_ABSENCE_GRACE_SECONDS — the
        inflight check parks it needs_review and must not refund; once
        older than the window the same view is proven not_sent."""
        quote_id = _insert_quote()
        sell_env["transfers"] = [_lock_tx(quote_id)]
        await sellmon.poll_sells_once()

        row = get_sell_lock_by_ait_tx_hash("0x" + "aa" * 32)
        assert row["status"] == "releasing"
        assert len(sell_env["eth_sends"]) == 1

        # RPC sees nothing: no tx, no receipt, nonce not visibly used.
        await sellmon.poll_sells_once()
        row = get_sell_lock_by_ait_tx_hash("0x" + "aa" * 32)
        assert row["status"] == "needs_review"
        assert not sell_env["ait_sends"]  # no refund issued

        # Past the grace window the same absence proves not_sent.
        _backdate_lock_release("0x" + "aa" * 32, wdm.ETH_RELEASE_ABSENCE_GRACE_SECONDS + 60)
        _patch_absence_confirmed(monkeypatch)
        await sellmon.poll_sells_once()
        row = get_sell_lock_by_ait_tx_hash("0x" + "aa" * 32)
        assert row["status"] in ("refund_pending", "refunding")
        assert len(sell_env["ait_sends"]) == 1


class TestGraceLogLevel:
    """ETH-15: an in-grace absence parks needs_review but logs at WARNING
    (routine propagation lag); 'unknown' for any other reason stays ERROR."""

    def _sell_records(self, caplog):
        return [(r.levelno, r.getMessage()) for r in caplog.records if r.name == "wallet_app.bridge.sell_escrow_monitor"]

    @pytest.mark.asyncio
    async def test_in_grace_absence_logs_warning_not_error(self, sell_env, monkeypatch, caplog):
        import logging

        quote_id = _insert_quote()
        sell_env["transfers"] = [_lock_tx(quote_id)]
        await sellmon.poll_sells_once()  # releases — row goes 'releasing'
        assert get_sell_lock_by_ait_tx_hash("0x" + "aa" * 32)["status"] == "releasing"

        sell_env["transfers"] = []
        with caplog.at_level(logging.WARNING, logger="wallet_app.bridge.sell_escrow_monitor"):
            await sellmon.poll_sells_once()  # RPC sees nothing — in-grace
        row = get_sell_lock_by_ait_tx_hash("0x" + "aa" * 32)
        assert row["status"] == "needs_review"
        msgs = self._sell_records(caplog)
        assert any(lvl == logging.WARNING and "absence grace" in m for lvl, m in msgs)
        assert not any(lvl >= logging.ERROR for lvl, m in msgs)

    @pytest.mark.asyncio
    async def test_non_absence_unknown_still_errors(self, sell_env, monkeypatch, caplog):
        """A consumed nonce without a receipt is a real 'unknown' — ERROR."""
        import logging

        quote_id = _insert_quote()
        sell_env["transfers"] = [_lock_tx(quote_id)]
        await sellmon.poll_sells_once()
        sell_env["transfers"] = []
        # Release nonce consumed, recorded hash never landed.
        sell_env["nonces"]["latest"] = 8
        sell_env["nonces"]["pending"] = 8

        with caplog.at_level(logging.WARNING, logger="wallet_app.bridge.sell_escrow_monitor"):
            await sellmon.poll_sells_once()
        row = get_sell_lock_by_ait_tx_hash("0x" + "aa" * 32)
        assert row["status"] == "needs_review"
        msgs = self._sell_records(caplog)
        assert any(lvl >= logging.ERROR and "unverifiable" in m for lvl, m in msgs)
        assert not any(lvl == logging.WARNING and "absence grace" in m for lvl, m in msgs)

    @pytest.mark.asyncio
    async def test_young_pending_release_logs_warning(self, sell_env, monkeypatch, caplog):
        """ETH-18 (the ETH-16 case): a just-broadcast release whose tx is
        visible but unmined/below depth is a routine delay — WARNING (the
        row did park needs_review), never ERROR, with reason and age."""
        import logging

        quote_id = _insert_quote()
        sell_env["transfers"] = [_lock_tx(quote_id)]
        await sellmon.poll_sells_once()
        row = get_sell_lock_by_ait_tx_hash("0x" + "aa" * 32)
        assert row["status"] == "releasing"

        sell_env["transfers"] = []
        tx_hash = row["eth_tx_hash"]
        monkeypatch.setattr(
            wdm,
            "_eth_rpc",
            _eth_rpc_stub(txs={tx_hash: {"hash": tx_hash}}, receipts={}, nonces={"latest": 0, "pending": 0}),
        )
        with caplog.at_level(logging.WARNING, logger="wallet_app.bridge.sell_escrow_monitor"):
            await sellmon.poll_sells_once()
        row = get_sell_lock_by_ait_tx_hash("0x" + "aa" * 32)
        assert row["status"] == "needs_review"
        msgs = self._sell_records(caplog)
        assert any(lvl == logging.WARNING and "reason=chain_view" in m and "age=" in m for lvl, m in msgs)
        assert not any(lvl >= logging.ERROR for lvl, m in msgs)

    @pytest.mark.asyncio
    async def test_old_pending_release_logs_error(self, sell_env, monkeypatch, caplog):
        """ETH-18: the same pending chain view past the grace window is
        genuinely unverifiable — stays ERROR with the reason named."""
        import logging

        quote_id = _insert_quote()
        sell_env["transfers"] = [_lock_tx(quote_id)]
        await sellmon.poll_sells_once()
        row = get_sell_lock_by_ait_tx_hash("0x" + "aa" * 32)
        tx_hash = row["eth_tx_hash"]

        sell_env["transfers"] = []
        _backdate_lock_release("0x" + "aa" * 32, wdm.ETH_RELEASE_ABSENCE_GRACE_SECONDS + 60)
        _patch_absence_confirmed(monkeypatch)
        monkeypatch.setattr(
            wdm,
            "_eth_rpc",
            _eth_rpc_stub(txs={tx_hash: {"hash": tx_hash}}, receipts={}, nonces={"latest": 0, "pending": 0}),
        )
        with caplog.at_level(logging.WARNING, logger="wallet_app.bridge.sell_escrow_monitor"):
            await sellmon.poll_sells_once()
        row = get_sell_lock_by_ait_tx_hash("0x" + "aa" * 32)
        assert row["status"] == "needs_review"
        msgs = self._sell_records(caplog)
        assert any(lvl >= logging.ERROR and "unverifiable" in m and "reason=chain_view" in m for lvl, m in msgs)

    @pytest.mark.asyncio
    async def test_verify_error_logs_error(self, sell_env, monkeypatch, caplog):
        """An RPC failure is never routine — verify_error keeps ERROR even
        on a just-broadcast lock."""
        import logging

        quote_id = _insert_quote()
        sell_env["transfers"] = [_lock_tx(quote_id)]
        await sellmon.poll_sells_once()
        assert get_sell_lock_by_ait_tx_hash("0x" + "aa" * 32)["status"] == "releasing"

        sell_env["transfers"] = []

        async def _failing_rpc(method, params):
            raise RuntimeError("RPC unreachable")

        monkeypatch.setattr(wdm, "_eth_rpc", _failing_rpc)
        with caplog.at_level(logging.WARNING, logger="wallet_app.bridge.sell_escrow_monitor"):
            await sellmon.poll_sells_once()
        row = get_sell_lock_by_ait_tx_hash("0x" + "aa" * 32)
        assert row["status"] == "needs_review"
        msgs = self._sell_records(caplog)
        assert any(lvl >= logging.ERROR and "unverifiable" in m and "reason=verify_error" in m for lvl, m in msgs)


class TestDeadlines:
    @pytest.mark.asyncio
    async def test_deadline_refund(self, sell_env, monkeypatch):
        """A 'locked' row past SELL_RELEASE_DEADLINE is refunded, not released.

        #5197 inversion: the refund first scans the ETH chain for the
        payment — the row is seeded PRICED so the exact scan can run and
        prove the harness's clean chain. An unpriced row no longer
        auto-refunds at all (unprovable — it holds needs_review_sweep;
        pinned in test_refund_after_eth_5197)."""
        quote_id = _insert_quote()
        insert_sell_lock(
            ait_tx_hash="0x" + "de" * 32,
            quote_id=quote_id,
            shop_ait_address=SHOP_AIT,
            shop_eth_address=SHOP_ETH,
            amount_ait=Decimal("10"),
            eth_amount=Decimal("0.00093"),
            status="locked",
            locked_height=900,
        )
        # Simulate a lock seen 2h ago (SELL_RELEASE_DEADLINE default 3600s).
        monkeypatch.setattr(sellmon, "_lock_age_seconds", lambda row: 7200.0)

        await sellmon.poll_sells_once()
        row = get_sell_lock_by_ait_tx_hash("0x" + "de" * 32)
        assert row["status"] == "refunding"
        assert len(sell_env["ait_sends"]) == 1
        assert sell_env["ait_sends"][0]["to"] == SHOP_AIT
        assert not sell_env["eth_sends"]

        sell_env["transfers"] = [_sealed_sweep_tx(sell_ref="0x" + "de" * 32, to=SHOP_AIT, ait=Decimal("10"), nonce=0)]
        sell_env["escrow_nonce"] = 1
        await sellmon.poll_sells_once()
        row = get_sell_lock_by_ait_tx_hash("0x" + "de" * 32)
        assert row["status"] == "refunded"
        assert row["refund_tx_hash"] == "0x" + "77" * 32

    @pytest.mark.asyncio
    async def test_rpc_outage_cannot_refund_past_deadline(self, sell_env, monkeypatch):
        """A failed scan aborts the poll — a deadline-expired lock is not
        refunded on the strength of stale/broken chain data."""
        insert_sell_lock(
            ait_tx_hash="0x" + "df" * 32,
            shop_ait_address=SHOP_AIT,
            amount_ait=Decimal("10"),
            status="locked",
            locked_height=900,
        )
        monkeypatch.setattr(sellmon, "_lock_age_seconds", lambda row: 7200.0)

        async def _scan_fail(address: str) -> list[dict]:
            raise ConnectionError("chain RPC down")

        monkeypatch.setattr(sellmon, "_fetch_transfers_scan", _scan_fail)
        result = await sellmon.poll_sells_once()
        assert result["skipped"] is True
        row = get_sell_lock_by_ait_tx_hash("0x" + "df" * 32)
        assert row["status"] == "locked"  # untouched — retried next healthy poll
        assert not sell_env["ait_sends"]


class TestSettleResume:
    @pytest.mark.asyncio
    async def test_settling_row_recovered_by_nonce_after_restart(self, sell_env):
        """A 'settling' row whose broadcast sealed before the crash is
        recovered by strict outflow match — settled once, never re-sent."""
        insert_sell_lock(
            ait_tx_hash="0x" + "ee" * 32,
            shop_ait_address=SHOP_AIT,
            shop_eth_address=SHOP_ETH,
            amount_ait=Decimal("10"),
            eth_amount=Decimal("0.0009"),
            status="released",
            locked_height=900,
        )
        update_sell_lock_status("0x" + "ee" * 32, "settling", escrow_out_nonce=5)

        sell_env["transfers"] = [
            _sealed_sweep_tx(
                sell_ref="0x" + "ee" * 32,
                to=TEST_TREASURY,
                ait=Decimal("10"),
                nonce=5,
                tx_hash="0x" + "99" * 32,
            )
        ]
        await sellmon.poll_sells_once()

        row = get_sell_lock_by_ait_tx_hash("0x" + "ee" * 32)
        assert row["status"] == "settled"
        assert row["settle_tx_hash"] == "0x" + "99" * 32
        assert not sell_env["ait_sends"]  # recovered by nonce, not re-sent

    @pytest.mark.asyncio
    async def test_foreign_tx_at_recorded_nonce_never_credited(self, sell_env):
        """A *different* sealed tx at the recorded nonce (manual send) does
        not match nonce+recipient+amount+sell_ref — the row goes to
        needs_review, never 'settled' on somebody else's transaction."""
        insert_sell_lock(
            ait_tx_hash="0x" + "f0" * 32,
            shop_ait_address=SHOP_AIT,
            shop_eth_address=SHOP_ETH,
            amount_ait=Decimal("10"),
            eth_amount=Decimal("0.0009"),
            status="released",
            locked_height=900,
        )
        update_sell_lock_status("0x" + "f0" * 32, "settling", escrow_out_nonce=5)

        # A foreign sealed tx consumed nonce 5: right sender+nonce, wrong
        # recipient/amount/sell_ref. Account nonce has moved past it.
        sell_env["transfers"] = [
            _sealed_sweep_tx(
                sell_ref="0x" + "fe" * 32,  # different sell_ref
                to=TEST_TREASURY,
                ait=Decimal("10"),
                nonce=5,
                tx_hash="0x" + "88" * 32,
            )
        ]
        sell_env["escrow_nonce"] = 6
        await sellmon.poll_sells_once()

        row = get_sell_lock_by_ait_tx_hash("0x" + "f0" * 32)
        assert row["status"] == "needs_review_sweep"
        assert "unmatched" in (row["error"] or "")
        assert not row["settle_tx_hash"]
        assert not sell_env["ait_sends"]  # no blind re-send

        # Terminal for the machine: further polls must not route the row
        # into the release check (which would read 'sent' and re-sweep).
        sell_env["transfers"] = []
        await sellmon.poll_sells_once()
        await sellmon.poll_sells_once()
        row = get_sell_lock_by_ait_tx_hash("0x" + "f0" * 32)
        assert row["status"] == "needs_review_sweep"
        assert row["escrow_out_nonce"] == 5  # intent not re-bound to a fresh sweep
        assert not sell_env["ait_sends"]
        assert not sell_env["eth_sends"]
        """Crash-resume: stored blob re-broadcasts verbatim each poll while
        the nonce stays free, then the seal finalizes — never a new nonce."""
        insert_sell_lock(
            ait_tx_hash="0x" + "ef" * 32,
            shop_ait_address=SHOP_AIT,
            shop_eth_address=SHOP_ETH,
            amount_ait=Decimal("10"),
            eth_amount=Decimal("0.0009"),
            status="released",
            locked_height=900,
        )
        stored_blob = json.dumps({"type": "TRANSFER", "nonce": 5, "to": TEST_TREASURY})
        update_sell_lock_status("0x" + "ef" * 32, "settling", escrow_out_nonce=5, escrow_out_tx=stored_blob)
        sell_env["transfers"] = []  # nonce 5 never sealed
        sell_env["escrow_nonce"] = 5

        await sellmon.poll_sells_once()
        row = get_sell_lock_by_ait_tx_hash("0x" + "ef" * 32)
        assert row["status"] == "settling"  # in flight until sealed
        assert len(sell_env["ait_sends"]) == 1
        assert sell_env["ait_sends"][0]["nonce"] == 5

        # A second poll while still unsealed re-broadcasts the SAME blob.
        await sellmon.poll_sells_once()
        assert len(sell_env["ait_sends"]) == 2
        assert sell_env["ait_sends"][1]["nonce"] == 5

        sell_env["transfers"] = [_sealed_sweep_tx(sell_ref="0x" + "ef" * 32, to=TEST_TREASURY, ait=Decimal("10"), nonce=5)]
        sell_env["escrow_nonce"] = 6
        await sellmon.poll_sells_once()
        row = get_sell_lock_by_ait_tx_hash("0x" + "ef" * 32)
        assert row["status"] == "settled"
        assert row["settle_tx_hash"] == "0x" + "77" * 32


class TestSweepReviewIsTerminal:
    """A sweep-path 'needs_review_sweep' row is never auto-processed — the
    release check must not turn it back into released/refund_pending, and no
    new sweep may be signed for it. Only an operator action moves it."""

    @pytest.mark.asyncio
    async def test_missing_sweep_nonce_is_terminal(self, sell_env):
        quote_id = _insert_quote()
        insert_sell_lock(
            ait_tx_hash="0x" + "c1" * 32,
            quote_id=quote_id,
            shop_ait_address=SHOP_AIT,
            amount_ait=Decimal("10"),
            status="settling",
            locked_height=900,
        )
        # settling row with no persisted escrow nonce — undecidable.
        await sellmon.poll_sells_once()
        row = get_sell_lock_by_ait_tx_hash("0x" + "c1" * 32)
        assert row["status"] == "needs_review_sweep"
        assert "nonce missing" in (row["error"] or "")

        await sellmon.poll_sells_once()
        await sellmon.poll_sells_once()
        row = get_sell_lock_by_ait_tx_hash("0x" + "c1" * 32)
        assert row["status"] == "needs_review_sweep"
        assert not sell_env["ait_sends"]
        assert not sell_env["eth_sends"]
        # The lock still binds its quote — a sibling cannot claim it.
        bound = get_sell_lock_by_quote_id(quote_id, statuses=sellmon._SELL_BINDING_STATUSES)
        assert bound is not None and bound["ait_tx_hash"] == "0x" + "c1" * 32

    @pytest.mark.asyncio
    async def test_missing_sweep_blob_is_terminal(self, sell_env):
        quote_id = _insert_quote()
        insert_sell_lock(
            ait_tx_hash="0x" + "c2" * 32,
            quote_id=quote_id,
            shop_ait_address=SHOP_AIT,
            amount_ait=Decimal("10"),
            status="refunding",
            locked_height=900,
        )
        update_sell_lock_status("0x" + "c2" * 32, "refunding", escrow_out_nonce=5)
        sell_env["transfers"] = []  # nothing sealed at nonce 5
        sell_env["escrow_nonce"] = 5  # nonce still free, but no stored blob

        await sellmon.poll_sells_once()
        row = get_sell_lock_by_ait_tx_hash("0x" + "c2" * 32)
        assert row["status"] == "needs_review_sweep"
        assert "blob missing" in (row["error"] or "")

        await sellmon.poll_sells_once()
        await sellmon.poll_sells_once()
        row = get_sell_lock_by_ait_tx_hash("0x" + "c2" * 32)
        assert row["status"] == "needs_review_sweep"
        assert not sell_env["ait_sends"]
        assert not sell_env["eth_sends"]

    @pytest.mark.asyncio
    async def test_release_path_needs_review_still_resumes(self, sell_env, monkeypatch):
        """Reverse case: a *release*-path needs_review row keeps the old
        behaviour — a receipt that later turns up 'sent' resumes to
        'released' and its settle sweep proceeds."""
        h, e = "0x" + "c3" * 32, "0x" + "3c" * 32
        insert_sell_lock(
            ait_tx_hash=h,
            shop_ait_address=SHOP_AIT,
            shop_eth_address=SHOP_ETH,
            amount_ait=Decimal("10"),
            eth_amount=Decimal("0.0009"),
            status="needs_review",
            locked_height=900,
        )
        update_sell_lock_status(h, "needs_review", eth_tx_hash=e, release_nonce=9)
        monkeypatch.setattr(
            wdm,
            "_eth_rpc",
            _eth_rpc_stub(
                receipts={e: {"status": "0x1", "blockNumber": hex(450)}},
                nonces={"latest": 10, "pending": 10},
                block=460,
            ),
        )

        await sellmon.poll_sells_once()
        assert get_sell_lock_by_ait_tx_hash(h)["status"] == "released"

        await sellmon.poll_sells_once()
        row = get_sell_lock_by_ait_tx_hash(h)
        assert row["status"] == "settling"
        assert len(sell_env["ait_sends"]) == 1  # the settle sweep started


class TestSweepSerialization:
    """At most one escrow sweep is in flight; a new one waits for seal."""

    def _released_row(self, tx_hash: str, eth_hash: str, nonce: int) -> None:
        insert_sell_lock(
            ait_tx_hash=tx_hash,
            shop_ait_address=SHOP_AIT,
            shop_eth_address=SHOP_ETH,
            amount_ait=Decimal("10"),
            eth_amount=Decimal("0.0009"),
            status="released",
            locked_height=900,
        )
        update_sell_lock_status(tx_hash, "released", eth_tx_hash=eth_hash, release_nonce=nonce)

    @pytest.mark.asyncio
    async def test_two_rows_ready_one_sweep_per_poll(self, sell_env, monkeypatch):
        """Two settle-ready rows in one poll: the first sweeps, the second
        waits until the first is sealed — never two escrow sends at once."""
        h1, h2 = "0x" + "a1" * 32, "0x" + "a2" * 32
        e1, e2 = "0x" + "1a" * 32, "0x" + "2a" * 32
        self._released_row(h1, e1, 7)
        self._released_row(h2, e2, 8)
        monkeypatch.setattr(
            wdm,
            "_eth_rpc",
            _eth_rpc_stub(
                receipts={
                    e1: {"status": "0x1", "blockNumber": hex(450)},
                    e2: {"status": "0x1", "blockNumber": hex(450)},
                },
                nonces={"latest": 9, "pending": 9},
                block=460,
            ),
        )

        await sellmon.poll_sells_once()
        assert len(sell_env["ait_sends"]) == 1
        assert sell_env["ait_sends"][0]["nonce"] == 0
        r1, r2 = get_sell_lock_by_ait_tx_hash(h1), get_sell_lock_by_ait_tx_hash(h2)
        assert r1["status"] == "settling"  # in flight — not settled on broadcast
        assert r2["status"] == "released"  # deferred — the slot was busy

        # Seal the first; the second may now start its own sweep.
        sell_env["transfers"] = [_sealed_sweep_tx(sell_ref=h1, to=TEST_TREASURY, ait=Decimal("10"), nonce=0)]
        sell_env["escrow_nonce"] = 1
        await sellmon.poll_sells_once()
        r1, r2 = get_sell_lock_by_ait_tx_hash(h1), get_sell_lock_by_ait_tx_hash(h2)
        assert r1["status"] == "settled"
        assert r2["status"] == "settling"
        assert len(sell_env["ait_sends"]) == 2
        assert sell_env["ait_sends"][1]["nonce"] == 1  # fresh nonce post-seal

        sell_env["transfers"] = [_sealed_sweep_tx(sell_ref=h2, to=TEST_TREASURY, ait=Decimal("10"), nonce=1)]
        sell_env["escrow_nonce"] = 2
        await sellmon.poll_sells_once()
        assert get_sell_lock_by_ait_tx_hash(h1)["status"] == "settled"
        assert get_sell_lock_by_ait_tx_hash(h2)["status"] == "settled"
        assert len(sell_env["ait_sends"]) == 2  # exactly one payment each


class TestEscrowFeeFloat:
    """The escrow pays amount + 0.01 AIT fee per sweep; a short balance
    parks the row visibly instead of failing or signing blind."""

    @pytest.mark.asyncio
    async def test_settle_parks_on_fee_deficit_then_resumes(self, sell_env):
        insert_sell_lock(
            ait_tx_hash="0x" + "f1" * 32,
            shop_ait_address=SHOP_AIT,
            shop_eth_address=SHOP_ETH,
            amount_ait=Decimal("10"),
            eth_amount=Decimal("0.0009"),
            status="released",
            locked_height=900,
        )
        # Escrow holds the locked 10 AIT but nothing for the fee.
        sell_env["escrow_balance"] = Decimal("10")

        async def _sent(row):  # bypass the ETH re-verify for this unit
            await sellmon._settle_lock(sellmon._sell_config(), row)

        row = get_sell_lock_by_ait_tx_hash("0x" + "f1" * 32)
        await _sent(row)
        row = get_sell_lock_by_ait_tx_hash("0x" + "f1" * 32)
        assert row["status"] == "queued_fee_settle"
        assert "fee float deficit" in (row["error"] or "")
        assert "0.01" in (row["error"] or "")
        assert not sell_env["ait_sends"]

        # Operator seeds the fee float; the next attempt proceeds.
        sell_env["escrow_balance"] = Decimal("10.5")
        await sellmon._settle_lock(sellmon._sell_config(), row)
        row = get_sell_lock_by_ait_tx_hash("0x" + "f1" * 32)
        assert row["status"] == "settling"
        assert len(sell_env["ait_sends"]) == 1
        assert sell_env["ait_sends"][0]["fee"] == 360_000  # 0.01 AIT units

    @pytest.mark.asyncio
    async def test_refund_parks_on_fee_deficit(self, sell_env, monkeypatch):
        sell_env["escrow_balance"] = Decimal("10")  # locked 10, no fee float
        sell_env["transfers"] = [_lock_tx(None, tx_hash="0x" + "f2" * 32, height=100)]
        sell_env["chain_height"] = 300

        await sellmon.poll_sells_once()
        row = get_sell_lock_by_ait_tx_hash("0x" + "f2" * 32)
        assert row["status"] == "queued_fee_refund"
        assert "fee float deficit" in (row["error"] or "")
        assert not sell_env["ait_sends"]

        # Refill -> handler retries the refund with the original reason.
        sell_env["escrow_balance"] = Decimal("11")
        sell_env["transfers"] = []
        await sellmon.poll_sells_once()
        row = get_sell_lock_by_ait_tx_hash("0x" + "f2" * 32)
        assert row["status"] == "refunding"
        assert sell_env["ait_sends"][0]["to"] == SHOP_AIT

    @pytest.mark.asyncio
    async def test_reparked_refund_keeps_original_reason(self, sell_env):
        """Re-parking must not accumulate the deficit marker: the reason
        carried into the signed refund tx is the row's original reason,
        split at the shared marker — never the grown error string."""
        sell_env["escrow_balance"] = Decimal("10")  # locked 10, no fee float
        sell_env["transfers"] = [_lock_tx(None, tx_hash="0x" + "f3" * 32, height=100)]
        sell_env["chain_height"] = 300

        for _ in range(3):
            await sellmon.poll_sells_once()
            row = get_sell_lock_by_ait_tx_hash("0x" + "f3" * 32)
            assert row["status"] == "queued_fee_refund"
            error = row["error"] or ""
            assert error.count("escrow fee float deficit") == 1
            assert error.startswith("orphan lock — no matching quote")

        # Funded: the sweep proceeds — the on-chain reason is the fixed
        # #3354 vocabulary token, not the free-form ledger text.
        sell_env["escrow_balance"] = Decimal("11")
        await sellmon.poll_sells_once()
        row = get_sell_lock_by_ait_tx_hash("0x" + "f3" * 32)
        assert row["status"] == "refunding"
        assert sell_env["ait_sends"][0]["to"] == SHOP_AIT
        assert sell_env["ait_sends"][0]["payload"]["reason"] == "orphan_lock"


class TestConfigSafety:
    def test_missing_chain_id_refuses(self, sell_env, monkeypatch):
        """No CHAIN_ID env -> the monitor refuses to sign rather than fall
        back to ait-localnet."""
        monkeypatch.delenv("CHAIN_ID", raising=False)
        enabled, reason = sellmon.sell_config_status()
        assert not enabled
        assert "CHAIN_ID" in reason

    @pytest.mark.asyncio
    async def test_missing_chain_id_poll_skips(self, sell_env, monkeypatch):
        monkeypatch.delenv("CHAIN_ID", raising=False)
        result = await sellmon.poll_sells_once()
        assert result["skipped"] is True
        assert "CHAIN_ID" in result["reason"]

    @pytest.mark.asyncio
    async def test_scan_fetches_unbounded(self, sell_env):
        """The lock scan's coverage is structural — the cursor-bounded fetch
        pages to the bottom of history and every sealed inflow lands in the
        durable scan inbox before the cursor moves (#3349/#5019), so a poll
        can never page-truncate away a lock."""
        quote_id = _insert_quote()
        sell_env["transfers"] = [
            _lock_tx(quote_id, tx_hash="0x" + f"{i + 1:064x}", sender=f"0x{i + 1:040x}") for i in range(30)
        ]
        await sellmon.poll_sells_once()
        from wallet_app.bridge import bridge_db as db

        conn = sqlite3.connect(db.DB_PATH)
        try:
            count = conn.execute("SELECT COUNT(*) FROM escrow_scan_inbox").fetchone()[0]
        finally:
            conn.close()
        assert count == 30, "every seeded inflow must be inboxed in a single poll — no truncation"


class TestSellRoutes:
    """Route-level validation for the sell endpoints."""

    @pytest.fixture
    def client(self, sell_env, monkeypatch):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        from wallet_app.bridge.bridge_routes import bridge_router
        from wallet_app.deps import require_admin_api_key

        app = FastAPI()
        app.include_router(bridge_router)
        app.dependency_overrides[require_admin_api_key] = lambda: None
        return TestClient(app)

    def test_quote_returns_required_shape(self, client):
        resp = client.post(
            "/v1/bridge/sell/quote",
            json={"ait_amount": "10", "eth_address": SHOP_ETH, "ait_address": SHOP_AIT},
        )
        assert resp.status_code == 200
        body = resp.json()
        for key in ("quote_id", "rate", "fee_ait", "eth_amount", "expires_at"):
            assert key in body, f"missing {key}"
        assert body["escrow_address"]
        quote = get_sell_quote(body["quote_id"])
        assert quote["status"] == "quoted"

    def test_quote_rejects_negative_amount(self, client):
        resp = client.post(
            "/v1/bridge/sell/quote",
            json={"ait_amount": "-5", "eth_address": SHOP_ETH, "ait_address": SHOP_AIT},
        )
        assert resp.status_code == 400

    def test_quote_rejects_missing_eth_address(self, client):
        resp = client.post(
            "/v1/bridge/sell/quote",
            json={"ait_amount": "10", "ait_address": SHOP_AIT},
        )
        assert resp.status_code == 400

    def test_quote_rejects_bad_eth_address(self, client):
        resp = client.post(
            "/v1/bridge/sell/quote",
            json={"ait_amount": "10", "eth_address": "not-an-address", "ait_address": SHOP_AIT},
        )
        assert resp.status_code == 400

    def test_quote_rejects_non_numeric_amount(self, client):
        resp = client.post(
            "/v1/bridge/sell/quote",
            json={"ait_amount": "lots", "eth_address": SHOP_ETH, "ait_address": SHOP_AIT},
        )
        assert resp.status_code == 400

    def test_quote_503_when_disabled(self, client, monkeypatch):
        monkeypatch.delenv("AIT_SELL_ESCROW", raising=False)
        resp = client.post(
            "/v1/bridge/sell/quote",
            json={"ait_amount": "10", "eth_address": SHOP_ETH, "ait_address": SHOP_AIT},
        )
        assert resp.status_code == 503

    def test_quote_503_on_stale_feed(self, client, monkeypatch):
        async def _stale():
            return None

        monkeypatch.setattr(sellmon, "get_eth_prices_fresh", _stale)
        resp = client.post(
            "/v1/bridge/sell/quote",
            json={"ait_amount": "10", "eth_address": SHOP_ETH, "ait_address": SHOP_AIT},
        )
        assert resp.status_code == 503

    def test_status_and_list(self, client):
        quote_id = _insert_quote()
        resp = client.get(f"/v1/bridge/sell/status/{quote_id}")
        assert resp.status_code == 200
        assert resp.json()["kind"] == "quote"
        assert resp.json()["quote_id"] == quote_id

        resp = client.get("/v1/bridge/sell/status/0xnonexistent")
        assert resp.status_code == 404

        resp = client.get("/v1/bridge/sell/list")
        assert resp.status_code == 200
        assert len(resp.json()["quotes"]) == 1

    def test_status_embeds_settled_lock_row(self, client):
        """SELL-59-FINDINGS-1: the quote row stays 'locked' once a lock is
        recorded — sell status must surface the lock row's live state."""
        quote_id = _insert_quote()
        tx_hash = "0x" + "e7" * 32
        insert_sell_lock(
            ait_tx_hash=tx_hash,
            quote_id=quote_id,
            shop_ait_address=SHOP_AIT,
            shop_eth_address=SHOP_ETH,
            amount_ait=Decimal("10"),
            eth_amount=Decimal("0.00093"),
            status="locked",
        )
        update_sell_lock_status(tx_hash, "settled", settle_tx_hash="0x" + "f8" * 32)

        resp = client.get(f"/v1/bridge/sell/status/{quote_id}")
        assert resp.status_code == 200
        body = resp.json()
        assert body["kind"] == "quote"
        assert body["status"] == "quoted"  # quote row untouched by the lock
        assert body["lock"]["status"] == "settled"
        assert body["lock"]["ait_tx_hash"] == tx_hash
        assert body["lock"]["settle_tx_hash"] == "0x" + "f8" * 32

    def test_status_quote_without_lock_has_null_lock(self, client):
        quote_id = _insert_quote()
        resp = client.get(f"/v1/bridge/sell/status/{quote_id}")
        assert resp.status_code == 200
        assert resp.json()["lock"] is None

    def test_quote_open_cap_429(self, client, monkeypatch):
        monkeypatch.setenv("SELL_MAX_OPEN_QUOTES_PER_SHOP", "2")
        monkeypatch.setenv("SELL_QUOTE_MIN_INTERVAL_SECONDS", "0")
        for _ in range(2):
            resp = client.post(
                "/v1/bridge/sell/quote",
                json={"ait_amount": "10", "eth_address": SHOP_ETH, "ait_address": SHOP_AIT},
            )
            assert resp.status_code == 200
        resp = client.post(
            "/v1/bridge/sell/quote",
            json={"ait_amount": "10", "eth_address": SHOP_ETH, "ait_address": SHOP_AIT},
        )
        assert resp.status_code == 429

    def test_quote_rate_limit_429(self, client, monkeypatch):
        monkeypatch.setenv("SELL_QUOTE_MIN_INTERVAL_SECONDS", "3600")
        resp = client.post(
            "/v1/bridge/sell/quote",
            json={"ait_amount": "10", "eth_address": SHOP_ETH, "ait_address": SHOP_AIT},
        )
        assert resp.status_code == 200
        resp = client.post(
            "/v1/bridge/sell/quote",
            json={"ait_amount": "10", "eth_address": SHOP_ETH, "ait_address": SHOP_AIT},
        )
        assert resp.status_code == 429

    def test_quote_503_when_flag_off(self, client, monkeypatch):
        monkeypatch.setenv("SELL_ESCROW_ENABLED", "false")
        resp = client.post(
            "/v1/bridge/sell/quote",
            json={"ait_amount": "10", "eth_address": SHOP_ETH, "ait_address": SHOP_AIT},
        )
        assert resp.status_code == 503
        assert "disabled" in resp.json()["detail"].lower()

    def test_expired_quotes_do_not_hold_cap_slots(self, sell_env, client, monkeypatch):
        """#3348: 'expired' quotes still admit late locks but hold no cap
        slot — nothing ever leaves 'expired', so counting them let a few
        quotes lock a shop out permanently."""
        monkeypatch.setenv("SELL_MAX_OPEN_QUOTES_PER_SHOP", "1")
        monkeypatch.setenv("SELL_QUOTE_MIN_INTERVAL_SECONDS", "0")
        victim = "0x" + "99" * 20
        for _ in range(3):
            qid = _insert_quote()
            update_sell_quote_status(qid, "expired")
        # All three quotes belong to SHOP_AIT; rewrite them onto the victim
        # is unnecessary — the cap keys on shop_ait_address, so use the
        # victim directly via the capped insert for a precise pin instead.
        conn_qid, reject = insert_sell_quote_capped(
            shop_ait_address=victim,
            shop_eth_address=SHOP_ETH,
            ait_amount=Decimal("10"),
            rate_eth_usd=Decimal("3000"),
            ait_usd=Decimal("0.28"),
            fee_ait=Decimal("0.05"),
            eth_amount=Decimal("0.0009"),
            expires_at="2999-01-01T00:00:00+00:00",
            feed_age_seconds=None,
            max_open=1,
            min_interval_seconds=0,
        )
        assert reject is None and conn_qid
        # One live 'quoted' quote now fills the victim's single slot.
        _qid2, reject2 = insert_sell_quote_capped(
            shop_ait_address=victim,
            shop_eth_address=SHOP_ETH,
            ait_amount=Decimal("10"),
            rate_eth_usd=Decimal("3000"),
            ait_usd=Decimal("0.28"),
            fee_ait=Decimal("0.05"),
            eth_amount=Decimal("0.0009"),
            expires_at="2999-01-01T00:00:00+00:00",
            feed_age_seconds=None,
            max_open=1,
            min_interval_seconds=0,
        )
        assert reject2 == "open_cap"
        # Expire the live quote — the slot frees even though 'expired'
        # rows still exist for the shop.
        update_sell_quote_status(conn_qid, "expired")
        qid3, reject3 = insert_sell_quote_capped(
            shop_ait_address=victim,
            shop_eth_address=SHOP_ETH,
            ait_amount=Decimal("10"),
            rate_eth_usd=Decimal("3000"),
            ait_usd=Decimal("0.28"),
            fee_ait=Decimal("0.05"),
            eth_amount=Decimal("0.0009"),
            expires_at="2999-01-01T00:00:00+00:00",
            feed_age_seconds=None,
            max_open=1,
            min_interval_seconds=0,
        )
        assert reject3 is None and qid3
        # And the count helper agrees: only 'quoted' rows count.
        assert count_open_sell_quotes(victim) == 1
        update_sell_quote_status(qid3, "expired")
        assert count_open_sell_quotes(victim) == 0

    def test_capped_insert_rejects_interval_atomically(self, sell_env):
        """#3348: the min-interval check inside the IMMEDIATE transaction
        rejects a too-soon second quote without inserting a row."""
        victim = "0x" + "88" * 20
        before = count_open_sell_quotes(victim)
        qid, reject = insert_sell_quote_capped(
            shop_ait_address=victim,
            shop_eth_address=SHOP_ETH,
            ait_amount=Decimal("10"),
            rate_eth_usd=Decimal("3000"),
            ait_usd=Decimal("0.28"),
            fee_ait=Decimal("0.05"),
            eth_amount=Decimal("0.0009"),
            expires_at="2999-01-01T00:00:00+00:00",
            feed_age_seconds=None,
            max_open=5,
            min_interval_seconds=3600,
        )
        assert reject is None and qid
        _qid2, reject2 = insert_sell_quote_capped(
            shop_ait_address=victim,
            shop_eth_address=SHOP_ETH,
            ait_amount=Decimal("10"),
            rate_eth_usd=Decimal("3000"),
            ait_usd=Decimal("0.28"),
            fee_ait=Decimal("0.05"),
            eth_amount=Decimal("0.0009"),
            expires_at="2999-01-01T00:00:00+00:00",
            feed_age_seconds=None,
            max_open=5,
            min_interval_seconds=3600,
        )
        assert reject2 == "interval"
        assert count_open_sell_quotes(victim) == before + 1

    def test_client_keyed_limit_cannot_be_spoofed_per_shop(self, client, monkeypatch):
        """#3348: rotating ait_address does not mint fresh buckets — the
        caller-keyed quota binds the client IP, not the claimed shop."""
        monkeypatch.setenv("SELL_QUOTE_MAX_PER_CLIENT_HOUR", "2")
        monkeypatch.setenv("SELL_MAX_OPEN_QUOTES_PER_SHOP", "50")
        monkeypatch.setenv("SELL_QUOTE_MIN_INTERVAL_SECONDS", "0")
        codes = []
        for i in range(3):
            # Each quote names a DIFFERENT shop — per-shop limits never bind.
            resp = client.post(
                "/v1/bridge/sell/quote",
                json={
                    "ait_amount": "10",
                    "eth_address": SHOP_ETH,
                    "ait_address": "0x" + f"{i:040x}",
                },
            )
            codes.append(resp.status_code)
        assert codes[:2] == [200, 200]
        assert codes[2] == 429
        assert "client" in resp.json()["detail"].lower()


class TestStatusHandlerDispatch:
    """The status->handler table must cover every open sell-lock status except
    needs_review_sweep (deliberately terminal for the machine)."""

    def test_handler_table_covers_open_statuses(self):
        assert set(sellmon._SELL_STATUS_HANDLERS) == set(_SELL_OPEN_STATUSES) - {"needs_review_sweep"}


class TestEthAmountStorage:
    """ETH-10c: eth_amount is TEXT affinity storing a plain-decimal string —
    never a REAL float; legacy NUMERIC rows still parse."""

    def test_quote_eth_amount_stores_plain_decimal_text(self, sell_env):
        """A tiny quote (0.01 AIT ≈ 9.3e-7 ETH — the exact case str() would
        render in scientific notation) must persist as plain TEXT."""
        from wallet_app.bridge import bridge_db as db

        quote_id = _insert_quote(ait_amount=Decimal("0.01"))
        conn = db._connect_db()
        try:
            kind, value = conn.execute(
                "SELECT typeof(eth_amount), eth_amount FROM bridge_sell_quotes WHERE id = ?", (quote_id,)
            ).fetchone()
        finally:
            conn.close()
        assert kind == "text"
        assert value == "0.00000093"  # format(v, 'f'), not the REAL '9.3e-07'
        assert "e" not in value.lower()

    def test_lock_eth_amount_stores_plain_decimal_text(self, sell_env):
        """The lock row (where the amount actually pays out) gets the same
        TEXT form — via insert and via the status update path."""
        from wallet_app.bridge import bridge_db as db

        h = "0x" + "cc" * 32
        insert_sell_lock(
            ait_tx_hash=h, shop_ait_address=SHOP_AIT, amount_ait=Decimal("0.01"), eth_amount=Decimal("0.00000093")
        )
        update_sell_lock_status(h, "released", eth_amount=Decimal("9.3e-7"))
        conn = db._connect_db()
        try:
            kind, value = conn.execute(
                "SELECT typeof(eth_amount), eth_amount FROM bridge_sell_locks WHERE ait_tx_hash = ?", (h,)
            ).fetchone()
        finally:
            conn.close()
        assert kind == "text"
        assert value == "0.00000093"

    def test_legacy_numeric_row_still_prices_a_lock(self, sell_env, tmp_path):
        """A row persisted by an old binary — NUMERIC column holding a REAL —
        still parses through the converter and prices its lock."""
        from wallet_app.bridge import bridge_db as db

        legacy = tmp_path / "legacy.db"
        conn = db._connect_db(str(legacy))
        conn.execute("CREATE TABLE legacy (ait_amount NUMERIC, eth_amount NUMERIC)")
        conn.execute("INSERT INTO legacy VALUES (?, ?)", (Decimal("0.05"), Decimal("0.00000510899882107927")))
        conn.commit()
        row = conn.execute("SELECT ait_amount, eth_amount FROM legacy").fetchone()
        conn.close()

        quote = {"ait_amount": row[0], "eth_amount": row[1]}
        priced = sellmon._eth_for_lock_at_quote(Decimal("0.05"), quote)
        assert priced == Decimal("0.00000510899882107927")

    def test_daily_cap_boundary_on_text_rows(self, sell_env):
        """Operator-pinned boundary: 0.02 committed + 0.01 incoming is admitted
        at the 0.03/day cap; anything more is refused. The SUM runs over TEXT
        values, so this also proves aggregate reads still coerce."""
        for i, amount in enumerate(("0.015", "0.005")):
            h = "0x" + str(i) * 64
            insert_sell_lock(ait_tx_hash=h, shop_ait_address=SHOP_AIT, amount_ait=Decimal("10"), status="locked")
            # #3352: committed rows carry the release hash like production.
            update_sell_lock_status(h, "released", eth_amount=Decimal(amount), eth_tx_hash="0x" + "cd" * 32 + str(i))
            update_sell_lock_status(h, "settled")

        committed = get_sell_eth_committed_since((datetime.now(UTC) - timedelta(hours=1)).isoformat())
        assert committed == Decimal("0.02")
        cap = Decimal("0.03")  # SELL_MAX_ETH_PER_DAY default
        assert not committed + Decimal("0.01") > cap  # 0.02 + 0.01 admitted
        assert committed + Decimal("0.0100001") > cap  # anything more refused


@pytest.mark.asyncio
async def test_fee_deficit_warning_logs_once_per_deficit(sell_env, caplog):
    """Log-once for the fee-float WARNING (wallet log-once row, pending
    registration): while the same deficit keeps a lock parked, every poll
    currently re-emits "escrow fee float short" at WARNING — journal noise
    that feeds the JournalErrors alert. One warning per deficit state;
    a deficit that CHANGES may warn again."""
    import logging

    insert_sell_lock(
        ait_tx_hash="0x" + "f3" * 32,
        shop_ait_address=SHOP_AIT,
        shop_eth_address=SHOP_ETH,
        amount_ait=Decimal("10"),
        eth_amount=Decimal("0.0009"),
        status="released",
        locked_height=900,
    )
    sell_env["escrow_balance"] = Decimal("10")  # locked 10, nothing for the fee

    caplog.set_level(logging.WARNING)
    cfg = sellmon._sell_config()
    row = get_sell_lock_by_ait_tx_hash("0x" + "f3" * 32)
    await sellmon._settle_lock(cfg, row)
    row = get_sell_lock_by_ait_tx_hash("0x" + "f3" * 32)
    await sellmon._settle_lock(cfg, row)  # second poll, same deficit

    warns = [r for r in caplog.records if r.levelno >= logging.WARNING and "fee float short" in r.getMessage()]
    assert len(warns) == 1


@pytest.mark.asyncio
async def test_float_marked_topup_creates_no_lock(sell_env, caplog):
    """WALLET-FLOAT-LOCK (#404): a top-up carrying a payload marker
    (sell_float) is a float send, not a sell lock — the scan must skip it
    regardless of sender, so a mistyped or rotating float wallet can never
    create a lock that parks and warns every poll. Fails until the scan
    honors the marker (option B, WALLET-FLOAT-LOCK-B.md)."""
    import logging

    tx = _lock_tx(None, tx_hash="0x" + "f4" * 32, height=100, ait=Decimal("100"), sender="0x" + "f0" * 20)
    tx["payload"] = {"sell_float": True}
    sell_env["transfers"] = [tx]
    caplog.set_level(logging.WARNING)
    await sellmon.poll_sells_once()
    assert get_sell_lock_by_ait_tx_hash("0x" + "f4" * 32) is None


@pytest.mark.asyncio
async def test_loop_warns_on_preflight_skip(sell_env, monkeypatch, caplog):
    """#2354: same silent-skip fix on the sell lane — a dead key slot must
    warn, not vanish into the DEBUG poll summary."""
    import logging

    async def _skipped(dedup=None):
        return {"scanned": 0, "recorded": 0, "processed": 0, "skipped": True, "reason": "escrow key slot unusable: missing"}

    monkeypatch.setattr(sellmon, "poll_sells_once", _skipped)
    monkeypatch.setenv("SELL_POLL_INTERVAL", "1")
    with caplog.at_level(logging.WARNING, logger="wallet_app.bridge.sell_escrow_monitor"):
        task = asyncio.create_task(sellmon.sell_monitor_loop())
        await asyncio.sleep(0.3)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert "Sell escrow monitor poll skipped (1 consecutive): escrow key slot unusable" in caplog.text


class TestCanonicalRecheck:
    """#2889/AUDIT-MONEY-59: the seal-depth gate is arithmetic only — the
    inbound lock tx must still be canonically sealed 'confirmed' before ETH
    is released or escrowed AIT is swept out. A reorged-out lock pays
    nothing and is marked terminal 'reorged' (the reorg un-burned the AIT —
    there is nothing to refund)."""

    @pytest.mark.asyncio
    async def test_reorged_out_lock_never_releases_eth(self, sell_env):
        quote_id = _insert_quote()
        sell_env["transfers"] = [_lock_tx(quote_id)]
        sell_env["canonical_txs"] = {"0x" + "aa" * 32: None}

        await sellmon.poll_sells_once()
        row = get_sell_lock_by_ait_tx_hash("0x" + "aa" * 32)
        # #3347: one 404 is not proof — the row waits for repeated absence.
        assert row["status"] != "reorged"
        assert sell_env["eth_sends"] == []
        assert sell_env["ait_sends"] == []

        for _ in range(ses._INBOUND_ABSENT_POLLS):
            await sellmon.poll_sells_once()
            if get_sell_lock_by_ait_tx_hash("0x" + "aa" * 32)["status"] == "reorged":
                break
        row = get_sell_lock_by_ait_tx_hash("0x" + "aa" * 32)
        assert row["status"] == "reorged"
        assert sell_env["eth_sends"] == []
        assert sell_env["ait_sends"] == []

    @pytest.mark.asyncio
    async def test_resealed_lock_restarts_depth_wait(self, sell_env):
        quote_id = _insert_quote()
        sell_env["transfers"] = [_lock_tx(quote_id)]
        # Canonical view: the lock re-sealed at head — depth 0 on the new position.
        sell_env["canonical_txs"] = {
            "0x" + "aa" * 32: {"status": "confirmed", "block_height": 1000, "block_hash": "0x" + "cc" * 32}
        }

        await sellmon.poll_sells_once()
        row = get_sell_lock_by_ait_tx_hash("0x" + "aa" * 32)
        assert row["status"] == "locked"
        assert row["locked_height"] == 1000
        assert row["lock_block_hash"] == "0x" + "cc" * 32
        assert sell_env["eth_sends"] == []

        # Bury the new position past seal depth -> releases normally.
        sell_env["chain_height"] = 1004
        sell_env["canonical_txs"] = {}
        await sellmon.poll_sells_once()
        assert len(sell_env["eth_sends"]) == 1

    @pytest.mark.asyncio
    async def test_mempool_lock_waits_for_reseal(self, sell_env):
        quote_id = _insert_quote()
        sell_env["transfers"] = [_lock_tx(quote_id)]
        sell_env["canonical_txs"] = {"0x" + "aa" * 32: {"status": "pending", "block_height": None}}

        await sellmon.poll_sells_once()
        row = get_sell_lock_by_ait_tx_hash("0x" + "aa" * 32)
        assert row["status"] == "locked"
        assert sell_env["eth_sends"] == []

        sell_env["canonical_txs"] = {}
        sell_env["transfers"] = []
        await sellmon.poll_sells_once()
        assert len(sell_env["eth_sends"]) == 1

    @pytest.mark.asyncio
    async def test_orphan_refund_refused_on_reorged_lock(self, sell_env):
        sell_env["transfers"] = [_lock_tx(None, tx_hash="0x" + "bb" * 32, height=100)]
        sell_env["chain_height"] = 300
        # The lock reorged out before the orphan window even elapsed — the
        # refund sweep must refuse to pay out AIT that never arrived.
        sell_env["canonical_txs"] = {"0x" + "bb" * 32: None}
        for _ in range(ses._INBOUND_ABSENT_POLLS + 1):
            await sellmon.poll_sells_once()
            if get_sell_lock_by_ait_tx_hash("0x" + "bb" * 32)["status"] == "reorged":
                break
        row = get_sell_lock_by_ait_tx_hash("0x" + "bb" * 32)
        assert row["status"] == "reorged"
        assert sell_env["ait_sends"] == []

    @pytest.mark.asyncio
    async def test_settle_refused_on_reorged_lock(self, sell_env):
        insert_sell_lock(
            ait_tx_hash="0x" + "f5" * 32,
            shop_ait_address=SHOP_AIT,
            shop_eth_address=SHOP_ETH,
            amount_ait=Decimal("10"),
            eth_amount=Decimal("0.0009"),
            status="released",
            locked_height=900,
        )
        sell_env["canonical_txs"] = {"0x" + "f5" * 32: None}
        cfg = sellmon._sell_config()
        for _ in range(ses._INBOUND_ABSENT_POLLS):
            await sellmon._settle_lock(cfg, get_sell_lock_by_ait_tx_hash("0x" + "f5" * 32))
            if get_sell_lock_by_ait_tx_hash("0x" + "f5" * 32)["status"] == "reorged":
                break
        row = get_sell_lock_by_ait_tx_hash("0x" + "f5" * 32)
        assert row["status"] == "reorged"
        assert sell_env["ait_sends"] == []

    @pytest.mark.asyncio
    async def test_flapping_absence_never_reorgs(self, sell_env):
        """#3347: the absence count is consecutive-only — a canonical view
        that flaps (404, sealed, 404) must never accumulate to the
        'reorged' verdict."""
        lock_hash = "0x" + "d4" * 32
        insert_sell_lock(
            ait_tx_hash=lock_hash,
            shop_ait_address=SHOP_AIT,
            shop_eth_address=SHOP_ETH,
            amount_ait=Decimal("10"),
            eth_amount=Decimal("0.0009"),
            status="released",
            locked_height=900,
        )
        row = {"ait_tx_hash": lock_hash}

        sell_env["canonical_txs"] = {lock_hash: None}
        assert (await ses._check_inbound_lock(row))[0] == "wait"
        sell_env["canonical_txs"] = {}  # sealed 'confirmed' again — resets
        assert (await ses._check_inbound_lock(row))[0] == "ok"
        # Two more absences — still short of the threshold, never reorged.
        sell_env["canonical_txs"] = {lock_hash: None}
        assert (await ses._check_inbound_lock(row))[0] == "wait"
        assert (await ses._check_inbound_lock(row))[0] == "wait"
        assert (await ses._check_inbound_lock(row))[0] == "reorged"

    @pytest.mark.asyncio
    async def test_failed_sealed_lock_reorgs_without_grace(self, sell_env):
        """#3347: a canonically sealed-but-failed inbound tx is chain data,
        not absence — it stays immediately terminal, no repeated polls."""
        lock_hash = "0x" + "e5" * 32
        insert_sell_lock(
            ait_tx_hash=lock_hash,
            shop_ait_address=SHOP_AIT,
            shop_eth_address=SHOP_ETH,
            amount_ait=Decimal("10"),
            eth_amount=Decimal("0.0009"),
            status="released",
            locked_height=900,
        )
        row = {"ait_tx_hash": lock_hash}
        sell_env["canonical_txs"] = {lock_hash: {"status": "failed", "block_height": 500, "block_hash": None}}
        assert (await ses._check_inbound_lock(row))[0] == "reorged"


class TestOutflowSealDepthGate:
    """#2891: the outbound escrow sweep's terminal write needs the same
    reorg protection the inbound lock got in #2889 — a depth-0 'sealed'
    match in the transfers view can still reorg out, and 'settled'/
    'refunded' written on it records a payment that never happened."""

    @pytest.mark.asyncio
    async def test_shallow_sealed_outflow_waits_for_depth(self, sell_env):
        """Outflow sealed at the tip (depth 0 < SELL_SEAL_DEPTH) must not
        write 'settled' — the row stays in flight until the tx is buried."""
        insert_sell_lock(
            ait_tx_hash="0x" + "a1" * 32,
            shop_ait_address=SHOP_AIT,
            shop_eth_address=SHOP_ETH,
            amount_ait=Decimal("10"),
            eth_amount=Decimal("0.0009"),
            status="released",
            locked_height=900,
        )
        update_sell_lock_status("0x" + "a1" * 32, "settling", escrow_out_nonce=5)
        outflow_hash = "0x" + "77" * 32
        sell_env["transfers"] = [
            _sealed_sweep_tx(sell_ref="0x" + "a1" * 32, to=TEST_TREASURY, ait=Decimal("10"), nonce=5, tx_hash=outflow_hash)
        ]
        sell_env["escrow_nonce"] = 6
        # Canonical view agrees the tx is sealed — but only at the tip.
        sell_env["canonical_txs"] = {
            outflow_hash: {"tx_hash": outflow_hash, "status": "confirmed", "block_height": 1000, "block_hash": None}
        }
        await sellmon.poll_sells_once()
        row = get_sell_lock_by_ait_tx_hash("0x" + "a1" * 32)
        assert row["status"] == "settling"  # depth gate — no terminal write
        assert not row["settle_tx_hash"]

        # Once the canonical tx is buried deep enough, the same match settles.
        sell_env["canonical_txs"] = {
            outflow_hash: {"tx_hash": outflow_hash, "status": "confirmed", "block_height": 900, "block_hash": None}
        }
        await sellmon.poll_sells_once()
        row = get_sell_lock_by_ait_tx_hash("0x" + "a1" * 32)
        assert row["status"] == "settled"
        assert row["settle_tx_hash"] == outflow_hash

    @pytest.mark.asyncio
    async def test_phantom_sealed_outflow_never_settles(self, sell_env):
        """The depth-0 view shows a matching 'sealed' outflow but the
        canonical chain no longer seals it (reorg) — the nonce logic must
        decide, never a terminal write on the phantom."""
        insert_sell_lock(
            ait_tx_hash="0x" + "a2" * 32,
            shop_ait_address=SHOP_AIT,
            shop_eth_address=SHOP_ETH,
            amount_ait=Decimal("10"),
            eth_amount=Decimal("0.0009"),
            status="released",
            locked_height=900,
        )
        update_sell_lock_status("0x" + "a2" * 32, "refunding", escrow_out_nonce=5, escrow_out_tx="{}")
        outflow_hash = "0x" + "77" * 32
        sell_env["transfers"] = [
            _sealed_sweep_tx(sell_ref="0x" + "a2" * 32, to=SHOP_AIT, ait=Decimal("10"), nonce=5, tx_hash=outflow_hash)
        ]
        # Canonical: the tx reorged out entirely.
        sell_env["canonical_txs"] = {outflow_hash: None}
        # The nonce was consumed by something else — undecidable, never 'refunded'.
        sell_env["escrow_nonce"] = 6
        await sellmon.poll_sells_once()
        row = get_sell_lock_by_ait_tx_hash("0x" + "a2" * 32)
        assert row["status"] == "needs_review_sweep"
        assert not row["refund_tx_hash"]

    @pytest.mark.asyncio
    async def test_phantom_outflow_with_free_nonce_rebroadcasts(self, sell_env):
        """Same phantom, but the intent nonce is still free — the stored
        blob re-broadcasts (the sweep genuinely never landed)."""
        insert_sell_lock(
            ait_tx_hash="0x" + "a3" * 32,
            shop_ait_address=SHOP_AIT,
            shop_eth_address=SHOP_ETH,
            amount_ait=Decimal("10"),
            eth_amount=Decimal("0.0009"),
            status="released",
            locked_height=900,
        )
        stored_blob = json.dumps({"type": "TRANSFER", "nonce": 5, "to": SHOP_AIT})
        update_sell_lock_status("0x" + "a3" * 32, "refunding", escrow_out_nonce=5, escrow_out_tx=stored_blob)
        outflow_hash = "0x" + "77" * 32
        sell_env["transfers"] = [
            _sealed_sweep_tx(sell_ref="0x" + "a3" * 32, to=SHOP_AIT, ait=Decimal("10"), nonce=5, tx_hash=outflow_hash)
        ]
        sell_env["canonical_txs"] = {outflow_hash: None}
        sell_env["escrow_nonce"] = 5  # nonce still free — original never sealed
        await sellmon.poll_sells_once()
        row = get_sell_lock_by_ait_tx_hash("0x" + "a3" * 32)
        assert row["status"] == "refunding"  # still in flight, not 'refunded'
        assert not row["refund_tx_hash"]
        assert sell_env["ait_sends"][-1] == json.loads(stored_blob)


class TestReleaseAdmissibleStatusGate:
    """#2893: ``_release_eth_for_lock`` CAS-predicated on whatever status the
    ledger happened to hold — a concurrent write-off ('written_off') or an
    already-resolved status was flipped back to 'releasing' and ETH still
    broadcast. The release may only predicate on release-admissible
    statuses ('locked'/'queued_reserve')."""

    @pytest.mark.asyncio
    async def test_release_refuses_written_off_row(self, sell_env):
        """Operator write-off lands while the release pass holds a 'locked'
        snapshot: no 'releasing' flip, no broadcast, row stays written_off."""
        lock_hash = "0x" + "a4" * 32
        insert_sell_lock(
            ait_tx_hash=lock_hash,
            shop_ait_address=SHOP_AIT,
            shop_eth_address=SHOP_ETH,
            amount_ait=Decimal("10"),
            eth_amount=Decimal("0.0009"),
            status="locked",
            locked_height=900,
        )
        # The write-off the audit describes: terminal, deliberate abandon.
        update_sell_lock_status(lock_hash, "written_off", expected_statuses={"locked"})
        cfg = sellmon._sell_config()
        stale = {**get_sell_lock_by_ait_tx_hash(lock_hash), "status": "locked"}

        await sellmon._release_eth_for_lock(cfg, stale, Decimal("0.0009"))

        assert sell_env["eth_sends"] == []
        row = get_sell_lock_by_ait_tx_hash(lock_hash)
        assert row["status"] == "written_off"
        assert not row["eth_tx_hash"]

    @pytest.mark.asyncio
    async def test_release_refuses_already_released_row(self, sell_env):
        """A 'released' ledger row means the ETH leg already resolved — a
        stale 'locked' snapshot must not double-pay the shop."""
        lock_hash = "0x" + "a5" * 32
        insert_sell_lock(
            ait_tx_hash=lock_hash,
            shop_ait_address=SHOP_AIT,
            shop_eth_address=SHOP_ETH,
            amount_ait=Decimal("10"),
            eth_amount=Decimal("0.0009"),
            status="released",
            locked_height=900,
        )
        cfg = sellmon._sell_config()
        stale = {**get_sell_lock_by_ait_tx_hash(lock_hash), "status": "locked"}

        await sellmon._release_eth_for_lock(cfg, stale, Decimal("0.0009"))

        assert sell_env["eth_sends"] == []
        assert get_sell_lock_by_ait_tx_hash(lock_hash)["status"] == "released"


class TestReleaseReserveSelfExclusion:
    """#2894: the releasing row's own eth_amount sits in
    _SELL_RESERVE_STATUSES, so _pending_eth_reserve() counted it AND the
    check subtracted it again inside `required` — a max-size release could
    never clear ``available - required >= min_reserve`` on a small float
    and queued forever."""

    @pytest.mark.asyncio
    async def test_max_size_release_not_double_counted(self, sell_env, monkeypatch):
        lock_hash = "0x" + "b1" * 32
        insert_sell_lock(
            ait_tx_hash=lock_hash,
            shop_ait_address=SHOP_AIT,
            shop_eth_address=SHOP_ETH,
            amount_ait=Decimal("10"),
            eth_amount=Decimal("0.01"),
            status="locked",
            locked_height=900,
        )

        # Float sized so the payment fits once the row's own reserve is
        # excluded: 0.022 - (0.01 + ~0.00003 gas) = ~0.012 >= 0.005, but
        # the unfixed double count leaves 0.022 - 0.02003 = ~0.002 < 0.005.
        async def _bal(_addr):
            return Decimal("0.022")

        monkeypatch.setattr(wdm, "_eth_balance", _bal)
        cfg = sellmon._sell_config()
        row = get_sell_lock_by_ait_tx_hash(lock_hash)

        await sellmon._release_eth_for_lock(cfg, row, Decimal("0.01"))

        assert len(sell_env["eth_sends"]) == 1
        assert get_sell_lock_by_ait_tx_hash(lock_hash)["status"] == "releasing"

    @pytest.mark.asyncio
    async def test_other_pending_locks_still_reserve(self, sell_env, monkeypatch):
        """Exclusion is by row identity — a second pending lock's
        eth_amount still counts against the float."""
        lock_hash = "0x" + "b2" * 32
        other_hash = "0x" + "b3" * 32
        for h, amt in ((lock_hash, Decimal("0.01")), (other_hash, Decimal("0.05"))):
            insert_sell_lock(
                ait_tx_hash=h,
                shop_ait_address=SHOP_AIT,
                shop_eth_address=SHOP_ETH,
                amount_ait=Decimal("10"),
                eth_amount=amt,
                status="locked",
                locked_height=900,
            )

        async def _bal(_addr):
            return Decimal("0.022")

        monkeypatch.setattr(wdm, "_eth_balance", _bal)
        cfg = sellmon._sell_config()
        row = get_sell_lock_by_ait_tx_hash(lock_hash)

        await sellmon._release_eth_for_lock(cfg, row, Decimal("0.01"))

        assert sell_env["eth_sends"] == []
        assert get_sell_lock_by_ait_tx_hash(lock_hash)["status"] == "queued_reserve"


class TestConfigEnvValidation:
    """#2895: _decimal_env accepted Decimal('Infinity')/NaN (the <= 0 check
    can't see them) and the seal-depth envs were raw int() parses —
    SELL_SEAL_DEPTH=0/-1 silently disabled the reorg gate."""

    @pytest.mark.parametrize("bad", ["Infinity", "-Infinity", "NaN"])
    @pytest.mark.parametrize(
        "env",
        [
            "SELL_MAX_ETH_PER_TX",
            "SELL_MAX_ETH_PER_DAY",
            "ETH_WITHDRAW_MIN_RESERVE",
            "BRIDGE_MAX_PAYOUT_FRACTION",
        ],
    )
    def test_non_finite_cap_refuses_start(self, sell_env, monkeypatch, env, bad):
        monkeypatch.setenv(env, bad)
        enabled, reason = sellmon.sell_config_status()
        assert not enabled
        assert env in reason

    @pytest.mark.parametrize("bad", ["0", "-2", "abc"])
    def test_sell_seal_depth_must_be_positive(self, sell_env, monkeypatch, bad):
        monkeypatch.setenv("SELL_SEAL_DEPTH", bad)
        enabled, reason = sellmon.sell_config_status()
        assert not enabled
        assert "SELL_SEAL_DEPTH" in reason

    def test_sell_seal_depth_falls_back_to_bridge_confirmations(self, sell_env, monkeypatch):
        monkeypatch.delenv("SELL_SEAL_DEPTH", raising=False)
        monkeypatch.setenv("BRIDGE_CONFIRMATIONS", "7")
        assert sellmon._sell_config().sell_seal_depth == 7

    def test_sell_seal_depth_default(self, sell_env, monkeypatch):
        monkeypatch.delenv("SELL_SEAL_DEPTH", raising=False)
        monkeypatch.delenv("BRIDGE_CONFIRMATIONS", raising=False)
        assert sellmon._sell_config().sell_seal_depth == 3


class TestPreIntentReleaseRetry:
    """#3328: a transient pre-intent release failure (gas/estimate RPC,
    balance read, release key, flock) must never reach the not-sent
    resolver — the lock stays 'locked' and a later poll retries."""

    @pytest.mark.asyncio
    async def test_transient_gas_rpc_leaves_lock_for_retry(self, sell_env, monkeypatch):
        import httpx

        quote_id = _insert_quote()
        sell_env["transfers"] = [_lock_tx(quote_id)]

        async def _gas_down():
            raise httpx.ConnectError("rpc down")

        monkeypatch.setattr(wdm, "_eth_gas_price", _gas_down)
        await sellmon.poll_sells_once()

        row = get_sell_lock_by_ait_tx_hash("0x" + "aa" * 32)
        # Pre-intent failure: still 'locked', no intent, no refund unwind.
        assert row["status"] == "locked"
        assert not row["eth_tx_hash"] and row["release_nonce"] is None
        assert sell_env["eth_sends"] == []
        assert sell_env["ait_sends"] == []

        # RPC heals — the next poll releases normally.
        async def _coro(value):
            return value

        monkeypatch.setattr(wdm, "_eth_gas_price", lambda: _coro(1_000_000_000))
        sell_env["transfers"] = []
        await sellmon.poll_sells_once()
        row = get_sell_lock_by_ait_tx_hash("0x" + "aa" * 32)
        assert row["status"] == "releasing"
        assert len(sell_env["eth_sends"]) == 1


class TestQuoteExpiryAtSealTime3360:
    """#3360: quote expiry was judged at processing time — a lock sealed
    before expires_at but processed after it (seal depth, poll lag,
    prechecks) got re-priced at the live rate. Expiry now compares
    expires_at against the sealing block's timestamp."""

    def _expired_quote_and_lock(self, sell_env):
        """Quote expired 1h ago; lock row sealed at height 500."""
        from wallet_app.bridge import bridge_db as db

        quote_id = _insert_quote()
        past = (datetime.now(UTC) - timedelta(hours=1)).isoformat()
        conn = db._connect_db()
        conn.execute("UPDATE bridge_sell_quotes SET expires_at = ? WHERE id = ?", (past, quote_id))
        conn.commit()
        conn.close()
        txh = "0x" + "f1" * 32
        insert_sell_lock(
            ait_tx_hash=txh,
            shop_ait_address=SHOP_AIT,
            amount_ait=Decimal("10"),
            quote_id=quote_id,
            status="locked",
            locked_height=500,
            lock_block_hash="0x" + "bb" * 32,
        )
        row = get_sell_lock_by_ait_tx_hash(txh)
        quote = get_sell_quote(quote_id)
        return quote_id, row, quote

    @pytest.mark.asyncio
    async def test_seal_before_expiry_keeps_quote_rate(self, sell_env, monkeypatch):
        from wallet_app.bridge import sell_escrow_settlement as settlement

        quote_id, row, quote = self._expired_quote_and_lock(sell_env)
        # Sealed 2h ago — before the quote's 1h-ago expiry.
        seal_ts = (datetime.now(UTC) - timedelta(hours=2)).isoformat()

        async def _block(height):
            return {"height": height, "hash": "0x" + "bb" * 32, "timestamp": seal_ts}

        monkeypatch.setattr(settlement, "_fetch_block_by_height", _block)
        out = await sellmon._price_lock_eth_amount(None, row, quote, quote_id)
        assert out == Decimal(str(quote["eth_amount"]))
        row2 = get_sell_lock_by_ait_tx_hash(row["ait_tx_hash"])
        assert row2["status"] == "locked"
        assert not row2["requoted"]
        assert get_sell_quote(quote_id)["status"] == "locked"

    @pytest.mark.asyncio
    async def test_seal_after_expiry_requotes(self, sell_env, monkeypatch):
        from wallet_app.bridge import sell_escrow_settlement as settlement

        quote_id, row, quote = self._expired_quote_and_lock(sell_env)
        # Sealed 30min ago — after the quote's 1h-ago expiry: genuinely late.
        seal_ts = (datetime.now(UTC) - timedelta(minutes=30)).isoformat()

        async def _block(height):
            return {"height": height, "hash": "0x" + "bb" * 32, "timestamp": seal_ts}

        async def _recompute(ait):
            return {"eth_amount": Decimal("0.5")}

        monkeypatch.setattr(settlement, "_fetch_block_by_height", _block)
        monkeypatch.setattr(settlement, "compute_sell_quote", _recompute)
        out = await sellmon._price_lock_eth_amount(None, row, quote, quote_id)
        assert out == Decimal("0.5")
        row2 = get_sell_lock_by_ait_tx_hash(row["ait_tx_hash"])
        assert row2["requoted"] == 1
        assert row2["error"] == "requoted after expiry"
        assert get_sell_quote(quote_id)["status"] == "expired"

    @pytest.mark.asyncio
    async def test_unprovable_seal_time_falls_back_to_processing_clock(self, sell_env, monkeypatch):
        from wallet_app.bridge import sell_escrow_settlement as settlement

        quote_id, row, quote = self._expired_quote_and_lock(sell_env)

        async def _block(height):
            return None  # block read failed — seal time unprovable

        async def _recompute(ait):
            return {"eth_amount": Decimal("0.5")}

        monkeypatch.setattr(settlement, "_fetch_block_by_height", _block)
        monkeypatch.setattr(settlement, "compute_sell_quote", _recompute)
        out = await sellmon._price_lock_eth_amount(None, row, quote, quote_id)
        assert out == Decimal("0.5")  # expired at processing -> requote, pre-#3360 behavior
        assert get_sell_lock_by_ait_tx_hash(row["ait_tx_hash"])["requoted"] == 1

    @pytest.mark.asyncio
    async def test_hash_mismatch_seal_time_unprovable(self, sell_env, monkeypatch):
        from wallet_app.bridge import sell_escrow_settlement as settlement

        quote_id, row, quote = self._expired_quote_and_lock(sell_env)
        seal_ts = (datetime.now(UTC) - timedelta(hours=2)).isoformat()

        async def _block(height):
            # Re-sealed at the same height under a different hash — the
            # recorded anchor no longer names this block.
            return {"height": height, "hash": "0x" + "cc" * 32, "timestamp": seal_ts}

        async def _recompute(ait):
            return {"eth_amount": Decimal("0.5")}

        monkeypatch.setattr(settlement, "_fetch_block_by_height", _block)
        monkeypatch.setattr(settlement, "compute_sell_quote", _recompute)
        out = await sellmon._price_lock_eth_amount(None, row, quote, quote_id)
        assert out == Decimal("0.5")
        assert get_sell_lock_by_ait_tx_hash(row["ait_tx_hash"])["requoted"] == 1


class TestSellStatusImpostorLock3361:
    """#3361: /sell/status/<quote_id> ran get_sell_lock_by_quote_id
    unfiltered — quote ids are listable via /sell/list, so a stranger
    paying into the escrow naming a live quote minted an orphan lock
    that won the earliest-created ordering over the shop's real lock."""

    STRANGER = "0x6666666666666666666666666666666666666666"

    def _impostor_then_real(self):
        quote_id = _insert_quote()
        # Stranger's payment naming the live quote id — recorded first,
        # so it wins plain created_at ordering.
        insert_sell_lock(
            ait_tx_hash="0x" + "e1" * 32,
            shop_ait_address=self.STRANGER,
            amount_ait=Decimal("10"),
            quote_id=quote_id,
            status="orphaned",
            error="lock sender does not match quote's shop_ait_address",
        )
        insert_sell_lock(
            ait_tx_hash="0x" + "e2" * 32,
            shop_ait_address=SHOP_AIT,
            amount_ait=Decimal("10"),
            quote_id=quote_id,
            status="locked",
        )
        return quote_id

    def test_db_lookup_filters_to_quote_shop(self, sell_env):
        quote_id = self._impostor_then_real()
        # Orphan-last ordering means even the unfiltered call surfaces the
        # bound lock — but the shop filter is what makes an impostor-only
        # quote show lock=None instead of a stranger's row.
        assert get_sell_lock_by_quote_id(quote_id)["status"] == "locked"
        scoped = get_sell_lock_by_quote_id(quote_id, shop_ait_address=SHOP_AIT)
        assert scoped["ait_tx_hash"] == "0x" + "e2" * 32
        assert scoped["status"] == "locked"

    def test_impostor_only_quote_scopes_to_none(self, sell_env):
        quote_id = _insert_quote()
        insert_sell_lock(
            ait_tx_hash="0x" + "e5" * 32,
            shop_ait_address=self.STRANGER,
            amount_ait=Decimal("10"),
            quote_id=quote_id,
            status="orphaned",
            error="lock sender does not match quote's shop_ait_address",
        )
        # Unfiltered still finds the orphan (admin/debug visibility);
        # the shop-scoped status lookup must not surface it.
        assert get_sell_lock_by_quote_id(quote_id) is not None
        assert get_sell_lock_by_quote_id(quote_id, shop_ait_address=SHOP_AIT) is None

    def test_non_orphan_preferred_within_shop(self, sell_env):
        quote_id = _insert_quote()
        # Same-shop orphan first (e.g. paid before the quote row was
        # visible to the scan), bound lock second — the bound row wins.
        insert_sell_lock(
            ait_tx_hash="0x" + "e3" * 32,
            shop_ait_address=SHOP_AIT,
            amount_ait=Decimal("10"),
            quote_id=quote_id,
            status="orphaned",
        )
        insert_sell_lock(
            ait_tx_hash="0x" + "e4" * 32,
            shop_ait_address=SHOP_AIT,
            amount_ait=Decimal("10"),
            quote_id=quote_id,
            status="locked",
        )
        lock = get_sell_lock_by_quote_id(quote_id, shop_ait_address=SHOP_AIT)
        assert lock["ait_tx_hash"] == "0x" + "e4" * 32

    def test_status_route_returns_shop_lock_not_impostor(self, sell_env):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        from wallet_app.bridge.bridge_routes import bridge_router

        quote_id = self._impostor_then_real()
        app = FastAPI()
        app.include_router(bridge_router)
        client = TestClient(app)
        resp = client.get(f"/v1/bridge/sell/status/{quote_id}")
        assert resp.status_code == 200
        body = resp.json()
        assert body["kind"] == "quote"
        assert body["lock"]["shop_ait_address"] == SHOP_AIT
        assert body["lock"]["status"] == "locked"


class TestSellFloatSumsAndQuotePurge3363:
    """#3363: sell-lane float sums ran SQL SUM() over TEXT eth_amount
    (binary-float rounding before Decimal ever saw it), and
    bridge_sell_quotes was never purged — every per-shop quote request
    and poll full-scanned an ever-growing history."""

    def test_pending_reserve_sums_as_exact_decimal(self, sell_env):
        # 0.1 + 0.2 is 0.30000000000000004 through binary float — the
        # reserve must come back as exact Decimal.
        insert_sell_lock(
            ait_tx_hash="0x" + "a1" * 32,
            shop_ait_address=SHOP_AIT,
            amount_ait=Decimal("10"),
            eth_amount=Decimal("0.1"),
            status="locked",
        )
        insert_sell_lock(
            ait_tx_hash="0x" + "a2" * 32,
            shop_ait_address=SHOP_AIT,
            amount_ait=Decimal("10"),
            eth_amount=Decimal("0.2"),
            status="queued_reserve",
        )
        assert get_sell_pending_eth_reserve() == Decimal("0.3")

    def test_committed_since_sums_as_exact_decimal(self, sell_env):
        for i, amt in enumerate(("0.1", "0.2")):
            txh = "0x" + f"b{i}" * 32
            insert_sell_lock(
                ait_tx_hash=txh,
                shop_ait_address=SHOP_AIT,
                amount_ait=Decimal("10"),
                eth_amount=Decimal(amt),
                status="locked",
            )
            # 'released' stamps released_at — the committed-since filter
            # key. #3352: the count keys on a recorded release hash — a
            # real 'released' row always carries one.
            assert update_sell_lock_status(txh, "released", eth_tx_hash="0x" + f"c{i}" * 32)
        assert get_sell_eth_committed_since("2000-01-01T00:00:00+00:00") == Decimal("0.3")

    def _age_quote(self, quote_id: str, status: str, created_at: str) -> None:
        from wallet_app.bridge import bridge_db as db

        conn = db._connect_db()
        conn.execute(
            "UPDATE bridge_sell_quotes SET status = ?, created_at = ? WHERE id = ?",
            (status, created_at, quote_id),
        )
        conn.commit()
        conn.close()

    def test_purge_drops_dead_quotes_keeps_live_references(self, sell_env):
        old = (datetime.now(UTC) - timedelta(days=30)).isoformat()
        recent = (datetime.now(UTC) - timedelta(hours=1)).isoformat()

        q_expired_old = _insert_quote()
        self._age_quote(q_expired_old, "expired", old)
        q_locked_old = _insert_quote()
        self._age_quote(q_locked_old, "locked", old)
        q_quoted_old = _insert_quote()
        self._age_quote(q_quoted_old, "quoted", old)  # poll's expiry pass owns 'quoted'
        q_recent = _insert_quote()
        self._age_quote(q_recent, "expired", recent)

        # An old 'locked' quote still bound to an OPEN lock must survive —
        # the settlement path re-reads it for admission/requote.
        q_bound_open = _insert_quote()
        self._age_quote(q_bound_open, "locked", old)
        insert_sell_lock(
            ait_tx_hash="0x" + "c1" * 32,
            shop_ait_address=SHOP_AIT,
            amount_ait=Decimal("10"),
            quote_id=q_bound_open,
            status="locked",
        )
        # Same for a quote bound to a TERMINAL lock — dead history, purge it.
        q_bound_done = _insert_quote()
        self._age_quote(q_bound_done, "locked", old)
        insert_sell_lock(
            ait_tx_hash="0x" + "c2" * 32,
            shop_ait_address=SHOP_AIT,
            amount_ait=Decimal("10"),
            quote_id=q_bound_done,
            status="refunded",
        )

        cutoff = (datetime.now(UTC) - timedelta(days=7)).isoformat()
        deleted = purge_old_sell_quotes(cutoff)
        assert deleted == 3  # expired_old, locked_old, locked+terminal-lock

        assert get_sell_quote(q_expired_old) is None
        assert get_sell_quote(q_locked_old) is None
        assert get_sell_quote(q_bound_done) is None
        assert get_sell_quote(q_quoted_old) is not None
        assert get_sell_quote(q_recent) is not None
        assert get_sell_quote(q_bound_open) is not None

    def test_shop_status_index_exists(self, sell_env):
        from wallet_app.bridge import bridge_db as db

        conn = db._connect_db()
        names = {
            r[0]
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'index' AND tbl_name = 'bridge_sell_quotes'")
        }
        conn.close()
        assert "idx_bridge_sell_quotes_shop_status" in names
        assert "idx_bridge_sell_quotes_status" in names

    def test_expire_pass_purges_past_retention(self, sell_env, monkeypatch):
        monkeypatch.setenv("SELL_QUOTE_RETENTION_SECONDS", "60")
        cfg = sellmon._sell_config()
        old = (datetime.now(UTC) - timedelta(days=30)).isoformat()
        q = _insert_quote()
        update_sell_quote_status(q, "expired")
        self._age_quote(q, "expired", old)
        sellmon._expire_stale_quotes(cfg)
        assert get_sell_quote(q) is None


class TestSellLockStatusVocabulary3359:
    """#3359: update_sell_lock_status wrote any status string — a typo
    dropped the row from every worklist and reserve sum silently — and
    COALESCE writes could never clear a stale error that later becomes
    the on-chain refund reason."""

    def test_unknown_status_rejected_on_update(self, sell_env):
        txh = "0x" + "a9" * 32
        insert_sell_lock(ait_tx_hash=txh, shop_ait_address=SHOP_AIT, amount_ait=Decimal("10"))
        with pytest.raises(ValueError, match="unknown sell lock status"):
            update_sell_lock_status(txh, "relasing")  # typo'd status
        row = get_sell_lock_by_ait_tx_hash(txh)
        assert row["status"] == "locked"  # untouched — still on the worklist

    def test_unknown_status_rejected_on_insert(self, sell_env):
        with pytest.raises(ValueError, match="unknown sell lock status"):
            insert_sell_lock(
                ait_tx_hash="0x" + "b9" * 32,
                shop_ait_address=SHOP_AIT,
                amount_ait=Decimal("10"),
                status="qued",
            )

    def test_clear_error_nulls_stale_reason(self, sell_env):
        txh = "0x" + "c9" * 32
        insert_sell_lock(ait_tx_hash=txh, shop_ait_address=SHOP_AIT, amount_ait=Decimal("10"))
        assert update_sell_lock_status(txh, "needs_review", error="rpc timeout")
        row = get_sell_lock_by_ait_tx_hash(txh)
        assert row["error"] == "rpc timeout"
        # Requeue clears the stale error — it must not become the refund reason.
        assert update_sell_lock_status(txh, "refund_pending", clear_error=True)
        row = get_sell_lock_by_ait_tx_hash(txh)
        assert row["status"] == "refund_pending"
        assert row["error"] is None

    def test_clear_error_wins_over_passed_value(self, sell_env):
        txh = "0x" + "d9" * 32
        insert_sell_lock(ait_tx_hash=txh, shop_ait_address=SHOP_AIT, amount_ait=Decimal("10"))
        assert update_sell_lock_status(txh, "needs_review", error="stale")
        assert update_sell_lock_status(txh, "needs_review", error="new", clear_error=True)
        assert get_sell_lock_by_ait_tx_hash(txh)["error"] is None

    def test_clear_escrow_intent_nulls_sweep_fields(self, sell_env):
        txh = "0x" + "e9" * 32
        insert_sell_lock(ait_tx_hash=txh, shop_ait_address=SHOP_AIT, amount_ait=Decimal("10"))
        assert update_sell_lock_status(txh, "settling", escrow_out_nonce=7, escrow_out_tx="0x" + "ee" * 32)
        row = get_sell_lock_by_ait_tx_hash(txh)
        assert row["escrow_out_nonce"] == 7
        assert update_sell_lock_status(txh, "settling", clear_escrow_intent=True)
        row = get_sell_lock_by_ait_tx_hash(txh)
        assert row["escrow_out_nonce"] is None
        assert row["escrow_out_tx"] is None

    def test_vocabulary_covers_handlers_and_partitions(self):
        from wallet_app.bridge import bridge_db as db
        from wallet_app.bridge import sell_escrow_settlement as settlement

        vocab = db._SELL_LOCK_STATUSES
        assert set(db._SELL_OPEN_STATUSES).isdisjoint(db._SELL_TERMINAL_STATUSES)
        assert vocab == set(db._SELL_OPEN_STATUSES) | set(db._SELL_TERMINAL_STATUSES)
        # Every poll worklist status has a handler; every handler status is in vocab.
        for status in db._SELL_OPEN_STATUSES:
            if status != "needs_review_sweep":
                assert status in settlement._SELL_STATUS_HANDLERS
        for status in settlement._SELL_STATUS_HANDLERS:
            assert status in vocab
