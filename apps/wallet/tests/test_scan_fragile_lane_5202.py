"""#5202 AUDIT-WALLET-RELEASE-SCAN-FRAGILE-1 — lane-level pins: the flaky
endpoint and the era skip wired through the real sell-lane release path.

The scan-level pins (test_scan_fragile_5202) prove the primitive; these
pins prove the plumbing: the auditor reproduced the defect at lane level
("one failed call discards the whole scan and it restarts at the next
poll"), so the lane itself is driven against an endpoint that fails now
and then, and the era skip is counted in block fetches through the real
release drive.

Era positioning: the conftest pins the service start 2h in the past. A
lock sealed now (the harness default) is IN-era — the auditor's normal
case, no scan. A lock sealed 1h before the start is the restore shape —
the scan must run. The seal is chain truth: the harness's seal-block stub
carries it, exactly where production reads it.
"""

from __future__ import annotations

import json
import time
from datetime import UTC, datetime

import pytest

from test_restore_first_release_sell_5092 import LOCK, _drive_release, _insert_quote
from test_sell_escrow_monitor import (
    TEST_ETH_ADDRESS,
    TEST_ETH_PRIVATE_KEY,
    _escrow_address,
    _install_chain_stubs,
)
from wallet_app.bridge import bridge_withdraw_monitor as wdm
from wallet_app.bridge import sell_escrow_settlement as ses
from wallet_app.bridge import sell_escrow_monitor as sellmon
from wallet_app.bridge.bridge_db import get_sell_lock_by_ait_tx_hash, init_db

# 1h before the pinned service start (conftest: now-2h) — the restore shape
SEAL_PRE_START_OFFSET = 3 * 3600


async def _aged_seal_block(height: int):
    """The restore shape as chain truth: the lock sealed 3h ago — 1h before
    the conftest-pinned service start — so the scan must run."""
    return {
        "height": height,
        "hash": "0x" + "bb" * 32,
        "timestamp": datetime.fromtimestamp(time.time() - SEAL_PRE_START_OFFSET, UTC).isoformat(),
    }


class CountingFlakyRpc:
    """Wrapper around the harness eth rpc stub: counts block fetches and
    fails each height's first fetch exactly once when flaky — the auditor's
    'endpoint that fails now and then', lane-level."""

    def __init__(self, inner, *, flaky: bool):
        self.inner = inner
        self.flaky = flaky
        self.block_fetches = 0
        self._failed: set = set()

    async def __call__(self, method: str, params: list) -> object:
        if method == "eth_getBlockByNumber":
            self.block_fetches += 1
            num = int(params[0], 16)
            if self.flaky and num not in self._failed:
                self._failed.add(num)
                raise RuntimeError(f"transient failure for block {num}")
        return await self.inner(method, params)


@pytest.fixture
def lane_env(tmp_path, monkeypatch):
    """The sell-monitor harness, shaped for scan-cost pins. Mirrors
    test_restore_first_release_sell_5092.sell_env deliberately."""
    from aitbc.security.encryption import encrypt_value
    from test_sell_escrow_monitor import TEST_ESCROW_KEY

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
    monkeypatch.setenv("SELL_TREASURY_ADDRESS", "0x" + "33" * 20)
    monkeypatch.setenv("SELL_ESCROW_ENABLED", "true")
    monkeypatch.setenv("BLOCKCHAIN_MODE", "hub")
    monkeypatch.setenv("AIT_USD_FIXED_PRICE", "0.28")
    monkeypatch.setenv("CHAIN_ID", "ait-testnet")
    monkeypatch.setenv("BLOCKCHAIN_RPC_URL", "http://localhost:0")
    for var in (
        "SELL_ESCROW_FUNDING_SOURCES",
        "SELL_MAX_ETH_PER_TX",
        "SELL_MAX_ETH_PER_DAY",
        "SELL_RELEASE_DEADLINE",
        "SELL_LOCK_ORPHAN_BLOCKS",
        "ETH_WITHDRAW_MIN_RESERVE",
    ):
        monkeypatch.delenv(var, raising=False)

    monkeypatch.setattr(wdm, "BRIDGE_ENABLED", True)
    monkeypatch.setattr(wdm, "ETH_WALLET_ADDRESS", TEST_ETH_ADDRESS)
    monkeypatch.setattr(wdm, "ETH_WALLET_PRIVATE_KEY", TEST_ETH_PRIVATE_KEY)
    monkeypatch.setattr(wdm, "BRIDGE_ADMIN_PRIVATE_KEY", "")
    monkeypatch.setattr(wdm, "ETH_WITHDRAW_GAS", "")
    monkeypatch.setattr(wdm, "BLOCKCHAIN_RPC_URL", "http://localhost:0")
    # scans walk hundreds of blocks — zero the retry backoff or the flaky
    # pins burn wall-clock on sleeps
    monkeypatch.setattr("wallet_app.bridge.bridge_withdraw_shared._SCAN_RPC_BACKOFF", 0.0, raising=False)

    state = {
        "eth_sends": [],
        "ait_sends": [],
        "escrow_nonce": 0,
        "escrow_balance": 1000,
        "chain_height": 1000,
        "receipts": {},
        "nonces": {"latest": 0, "pending": 0},
        "eth_blocks": {},
    }
    _install_chain_stubs(monkeypatch, state)

    from test_sell_escrow_monitor import _eth_rpc_stub

    inner = _eth_rpc_stub(receipts=state["receipts"], nonces=state["nonces"], blocks=state["eth_blocks"])
    counter = CountingFlakyRpc(inner, flaky=False)
    monkeypatch.setattr(wdm, "_eth_rpc", counter)
    state["counter"] = counter

    from unittest.mock import patch

    with patch("wallet_app.bridge.bridge_db.DB_PATH", str(db_path)):
        init_db()
        state["escrow"] = escrow
        yield state


@pytest.mark.asyncio
async def test_pl1_flaky_endpoint_release_still_proceeds(lane_env, monkeypatch):
    """The auditor's lane-level defect verbatim: the endpoint fails now and
    then — here EVERY block fetch fails exactly once. Pre-fix the scan died
    at the first failure and the row never released; the retried scan must
    complete and the restore-shaped sale must pay exactly once."""
    monkeypatch.setattr(ses, "_fetch_block_by_height", _aged_seal_block)
    monkeypatch.setattr(sellmon, "_fetch_block_by_height", _aged_seal_block)
    lane_env["counter"].flaky = True
    quote_id = _insert_quote()
    await _drive_release(lane_env, quote_id)
    assert len(lane_env["eth_sends"]) == 1, f"a flaky endpoint must not stall the sale — sends {lane_env['eth_sends']}"
    row = get_sell_lock_by_ait_tx_hash(LOCK)
    assert row["status"] == "releasing"
    # and the scan really walked through the retries — not a trivial pass
    assert lane_env["counter"].block_fetches > 200, (
        f"the scan must honestly reach the horizon through retries, {lane_env['counter'].block_fetches} fetches"
    )


@pytest.mark.asyncio
async def test_pl2_in_era_sale_needs_no_chain_walk(lane_env):
    """The auditor's cost defect verbatim, lane-level: a sale sealed in
    this instance's era (the harness default seal is now — hours after the
    pinned service start) cannot have been paid by an earlier run. The
    release must proceed without a single scan block fetch — the 300-600
    calls per sale the auditor measured collapse to zero."""
    quote_id = _insert_quote()
    await _drive_release(lane_env, quote_id)
    assert len(lane_env["eth_sends"]) == 1, "an in-era first release must proceed"
    assert lane_env["counter"].block_fetches == 0, (
        f"an in-era sale must not walk the chain at all — {lane_env['counter'].block_fetches} block fetches"
    )


@pytest.mark.asyncio
async def test_pl3_pre_start_sale_still_scans(lane_env, monkeypatch):
    """Both-ways control at lane level: a sale sealed BEFORE the service
    start (the restore shape) scans honestly — the skip never swallows the
    population the scan exists for."""
    monkeypatch.setattr(ses, "_fetch_block_by_height", _aged_seal_block)
    monkeypatch.setattr(sellmon, "_fetch_block_by_height", _aged_seal_block)
    quote_id = _insert_quote()
    await _drive_release(lane_env, quote_id)
    assert len(lane_env["eth_sends"]) == 1, "a clean-chain pre-start release must proceed"
    assert lane_env["counter"].block_fetches > 200, (
        f"a pre-start sale must scan honestly — only {lane_env['counter'].block_fetches} block fetches"
    )
