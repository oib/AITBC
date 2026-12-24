"""#5092 AUDIT-WALLET-RESTORED-LEDGER-PAYS-AGAIN-1 — exchange-lane ETH
first-release scan gate (audit case 4, ETH half).

The defect verbatim: "trade still open — ETH sent twice". A restored
ledger re-creates the settlement row without an intent; nothing local
proves the original timeline's payment to the seller. The gate scans the
ETH chain for a receipt-verified payment of exactly the row's recipient+
amount since the inbound lock's own chain time. Recipient+amount evidence
is HOLD-only, never adopt: the row parks the machine-terminal needs_review_sweep; inconclusive scans
fail closed through the lane's transient-reserve shape; cap-hit rows park
for review.

Harness: the exchange-settlement harness with the extended eth rpc stub —
scripted blocks carry the payment evidence; the scan executes honestly in
every drive.
"""

from __future__ import annotations

import pytest

import json
from decimal import Decimal
from pathlib import Path
from typing import Any
from unittest.mock import patch

from aitbc.security.encryption import encrypt_value
from test_exchange_settlement_monitor import (
    SELLER_ETH,
    TEST_ESCROW_KEY,
    TEST_ETH_ADDRESS,
    TEST_ETH_PRIVATE_KEY,
    TEST_TREASURY,
    _ESCROW_PASSWORD,
    _cfg,
    _escrow_address,
    _escrow_scan_page_stub,
    _eth_rpc_stub,
    _sell_lock_tx_stub,
    _trade_row,
)
from wallet_app.bridge import bridge_withdraw_monitor as wdm
from wallet_app.bridge import exchange_settlement_driver as esd
from wallet_app.bridge import exchange_settlement_monitor as esm
from wallet_app.bridge import sell_escrow_monitor as sellmon
from wallet_app.bridge.bridge_db import get_exchange_settlement, init_db

AMOUNT_WEI = 10**15  # the fixture row's eth_amount: 0.001 ETH
PAY_HASH = "0xpaid"


# the exchange-settlement harness machinery: plain builders + the documented
# harness stubs, wired into this file's own mirrored fixture (the codebase
# carries no cross-file fixture imports — the pin file is self-contained;
# kept deliberately in lockstep with test_exchange_settlement_monitor.exchange_env)


async def _restore_era_chain_block(height: int):
    """#5202: this whole file simulates RESTORED rows — locks sealed in the
    dead timeline, before this service start. The era skip reads the lock's
    chain-seal time; the default chain block stamps it now (in-era), which
    would skip the scans these pins exercise — vacuous passes. The honest
    restore positioning: seal 1h before the conftest-pinned service start
    (now-2h). Per-test rebinds still override."""
    import time as _time
    from datetime import UTC as _UTC
    from datetime import datetime as _datetime

    return {
        "height": height,
        "hash": "0x" + "bb" * 32,
        "timestamp": _datetime.fromtimestamp(_time.time() - 3 * 3600, _UTC).isoformat(),
    }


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

    monkeypatch.setattr(sellmon, "_fetch_block_by_height", _restore_era_chain_block)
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


def _payment_tx(
    to: str = SELLER_ETH, value: int = AMOUNT_WEI, tx_hash: str = PAY_HASH, sender: str = TEST_ETH_ADDRESS
) -> dict:
    return {
        "hash": tx_hash,
        "from": sender,
        "to": to,
        "value": hex(value),
        "nonce": hex(3),
    }


def _script_blocks(exchange_env, monkeypatch, blocks: dict, **kw):
    """Rebind the eth rpc stub with scripted evidence blocks."""
    monkeypatch.setattr(
        wdm,
        "_eth_rpc",
        _eth_rpc_stub(receipts=exchange_env["receipts"], nonces=exchange_env["nonces"], blocks=blocks, **kw),
    )


async def _drive(exchange_env):
    cfg = _cfg(exchange_env)
    row = _trade_row()
    await esm._handle_locked(cfg, row)
    return row


@pytest.mark.asyncio
async def test_p1_sealed_payment_since_lock_holds_never_repays(exchange_env, monkeypatch):
    """The case-4 defect verbatim: the original timeline's ETH payment to
    the seller is sealed on chain. The re-created settlement row must NOT
    pay again — it holds needs_review_sweep with the restore-suspect alert."""
    blocks = {499: {"transactions": [_payment_tx()]}}
    exchange_env["receipts"][PAY_HASH] = {"status": "0x1"}
    _script_blocks(exchange_env, monkeypatch, blocks)
    await _drive(exchange_env)
    assert exchange_env["eth_sends"] == [], (
        f"DOUBLE PAYMENT — release broadcast although the payment is sealed on chain: {exchange_env['eth_sends']}"
    )
    assert exchange_env["ait_sends"] == [], (
        f"COMPOUND LOSS — AIT leg broadcast on top of the sealed ETH payment: {exchange_env['ait_sends']}"
    )
    fresh = get_exchange_settlement("trade", 1)
    assert fresh["status"] == "needs_review_sweep", (
        f"the row must hold at the machine-terminal review status, got {fresh['status']} — "
        "plain needs_review decays: the lane refunds intent-less rows as never-broadcast"
    )


@pytest.mark.asyncio
async def test_p2_scan_inconclusive_fails_closed(exchange_env, monkeypatch):
    """ETH block fetches fail mid-scan — the scan cannot prove absence;
    nothing signs, the row stays retryable."""
    _script_blocks(exchange_env, monkeypatch, {}, block_fetch_errors=True)
    # the lane's transient contract verbatim: ReserveUnknownError re-raised
    # into the poll, nothing signed, nothing resolved — retried next pass
    with pytest.raises(wdm.ReserveUnknownError):
        await _drive(exchange_env)
    assert exchange_env["eth_sends"] == [], "signed a release with the scan inconclusive — fail-open"
    fresh = get_exchange_settlement("trade", 1)
    assert fresh["status"] == "locked", f"a transient scan failure must leave the row retryable, got {fresh['status']}"


@pytest.mark.asyncio
async def test_p3_clean_chain_release_proceeds(exchange_env):
    """Both-ways control: a genuine first release signs exactly once."""
    await _drive(exchange_env)
    assert len(exchange_env["eth_sends"]) == 1, "a genuine first release must proceed"
    fresh = get_exchange_settlement("trade", 1)
    assert fresh["status"] == "releasing"


@pytest.mark.asyncio
async def test_p4_reverted_match_does_not_hold(exchange_env, monkeypatch):
    """A matching tx that REVERTED moved no value — not payment evidence."""
    blocks = {499: {"transactions": [_payment_tx()]}}
    exchange_env["receipts"][PAY_HASH] = {"status": "0x0"}
    _script_blocks(exchange_env, monkeypatch, blocks)
    await _drive(exchange_env)
    assert len(exchange_env["eth_sends"]) == 1


@pytest.mark.asyncio
async def test_p5_payment_before_lock_time_does_not_hold(exchange_env, monkeypatch):
    """A match predating the inbound lock cannot be this row's payment —
    the scan horizon is the lock's chain time."""
    # #5202: the restore-era seal pushes the scan horizon beyond the harness
    # chain's dense span — script the horizon crossing honestly at block 300
    # so the walk terminates there and the pre-lock evidence at 100 is never
    # scanned — exactly the horizon mechanism this pin exists for.
    import time as _time

    blocks = {
        100: {"transactions": [_payment_tx()], "timestamp": 1000000000},
        300: {"transactions": [], "timestamp": int(_time.time()) - 5 * 3600},
    }
    exchange_env["receipts"][PAY_HASH] = {"status": "0x1"}
    _script_blocks(exchange_env, monkeypatch, blocks)
    await _drive(exchange_env)
    assert len(exchange_env["eth_sends"]) == 1


@pytest.mark.asyncio
async def test_p6_wrong_recipient_does_not_hold(exchange_env, monkeypatch):
    """A same-amount payment to a different recipient is not this row's."""
    blocks = {499: {"transactions": [_payment_tx(to="0x9999999999999999999999999999999999999999")]}}
    exchange_env["receipts"][PAY_HASH] = {"status": "0x1"}
    _script_blocks(exchange_env, monkeypatch, blocks)
    await _drive(exchange_env)
    assert len(exchange_env["eth_sends"]) == 1


@pytest.mark.asyncio
async def test_p7_wrong_amount_does_not_hold(exchange_env, monkeypatch):
    """A same-recipient payment of a different amount is not this row's."""
    blocks = {499: {"transactions": [_payment_tx(value=AMOUNT_WEI + 1)]}}
    exchange_env["receipts"][PAY_HASH] = {"status": "0x1"}
    _script_blocks(exchange_env, monkeypatch, blocks)
    await _drive(exchange_env)
    assert len(exchange_env["eth_sends"]) == 1


@pytest.mark.asyncio
async def test_p8_missing_lock_anchor_never_pays(exchange_env):
    """Control: a row without the lock_tx_hash anchor never pays — the
    invariant holds regardless of which layer holds it. Fresh anchorless
    rows are parked upstream by #3379 before the release; legacy rows hit
    the release deadline first; the gate's own missing-anchor hold is
    defense in depth behind both."""
    cfg = _cfg(exchange_env)
    row = _trade_row(lock_tx_hash=None)
    await esm._handle_locked(cfg, row)
    assert exchange_env["eth_sends"] == [], "signed without a scan horizon"
    fresh = get_exchange_settlement("trade", 1)
    assert fresh["status"] != "releasing", f"an anchorless row must never release, got {fresh['status']}"


@pytest.mark.asyncio
async def test_p9_unreadable_lock_block_fails_closed(exchange_env, monkeypatch):
    """The lock tx is canonical but its block is unreadable — the scan
    horizon unprovable at the gate itself (the upstream canonical check
    passes on the tx view): nothing signs, the row stays retryable."""

    async def _none_block(height):
        return None

    monkeypatch.setattr(sellmon, "_fetch_block_by_height", _none_block)
    with pytest.raises(wdm.ReserveUnknownError):
        await _drive(exchange_env)
    assert exchange_env["eth_sends"] == [], "signed without a provable scan horizon"
    fresh = get_exchange_settlement("trade", 1)
    assert fresh["status"] == "locked"


@pytest.mark.asyncio
async def test_p10_cap_hit_holds_never_guesses(exchange_env, monkeypatch):
    """The lock too old for the scan to reach its horizon within the block
    cap — the ancient-restore population. Held, never signed."""
    from datetime import UTC, datetime

    async def _old_block(height):
        return {"height": height, "hash": "0x" + "bb" * 32, "timestamp": datetime(2001, 9, 9, tzinfo=UTC).isoformat()}

    monkeypatch.setattr(sellmon, "_fetch_block_by_height", _old_block)
    from wallet_app.bridge import bridge_withdraw_shared

    orig = bridge_withdraw_shared._FIRST_RELEASE_SCAN_MAX_BLOCKS
    bridge_withdraw_shared._FIRST_RELEASE_SCAN_MAX_BLOCKS = 10
    try:
        await _drive(exchange_env)
    finally:
        bridge_withdraw_shared._FIRST_RELEASE_SCAN_MAX_BLOCKS = orig
    assert exchange_env["eth_sends"] == [], "signed although the scan never reached the horizon"
    fresh = get_exchange_settlement("trade", 1)
    assert fresh["status"] == "needs_review_sweep", f"a cap-hit row must hold machine-terminal, got {fresh['status']}"


@pytest.mark.asyncio
async def test_p11_foreign_sender_payment_does_not_hold(exchange_env, monkeypatch):
    """The payment must come from the bridge wallet — a third-party transfer
    of the same shape is coincidence, not evidence."""
    blocks = {499: {"transactions": [_payment_tx(sender="0x7777777777777777777777777777777777777777")]}}
    exchange_env["receipts"][PAY_HASH] = {"status": "0x1"}
    _script_blocks(exchange_env, monkeypatch, blocks)
    await _drive(exchange_env)
    assert len(exchange_env["eth_sends"]) == 1


@pytest.mark.asyncio
async def test_p12_held_row_never_decays_to_refund(exchange_env, monkeypatch):
    """The decisive multi-pass pin: a scan-held settlement must be machine-
    terminal. Plain needs_review is machine-owned — the inflight pass
    re-verifies it every poll and composes intent-less rows as
    never-broadcast, refunding on top of the original timeline's sealed
    payment. needs_review_sweep is terminal at the router: only an
    operator moves the row, across any number of passes."""
    blocks = {499: {"transactions": [_payment_tx()]}}
    exchange_env["receipts"][PAY_HASH] = {"status": "0x1"}
    _script_blocks(exchange_env, monkeypatch, blocks)
    cfg = _cfg(exchange_env)
    row = await _drive(exchange_env)
    fresh = get_exchange_settlement("trade", 1)
    assert fresh["status"] == "needs_review_sweep", f"setup — the scan must hold the row, got {fresh['status']}"
    for pass_no in range(3):
        await esd._process_settlement(cfg, {**row, "status": fresh["status"]})
        fresh = get_exchange_settlement("trade", 1)
        assert fresh["status"] == "needs_review_sweep", (
            f"pass {pass_no + 1}: the held row decayed to {fresh['status']} — the machine must never touch it"
        )
        assert exchange_env["ait_sends"] == [], (
            f"pass {pass_no + 1}: COMPOUND LOSS — AIT leg broadcast on top of the sealed ETH payment"
        )
        assert exchange_env["eth_sends"] == [], f"pass {pass_no + 1}: double payment"
