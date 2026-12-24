"""#5200 AUDIT-WALLET-RESTORE-WITHDRAW-REPRICED-1 — the withdrawal restore
scan misses the original payment when the price moved or the payment is
older than one hour (audit matrix verbatim, lane off — must fix before
the lane switches on).

The defects verbatim:

- the scan searches exactly the re-priced amount — any price movement
  since the original payment is a different amount, hence no match,
  hence a second payment;
- the scan horizon is the row's own creation minus one hour — a restored
  row is created NOW, so a payment sealed more than an hour before the
  restore is invisible;
- wanted: the search starts at the time of the withdrawal's AIT block
  (the burn's chain-seal time, which a payment can never precede); a
  payment to the same receiver with ANOTHER amount counts as a reason to
  hold.

Harness mirrors test_restore_first_release_5092 (throwaway DB, direct
``_release_eth_for_withdrawal`` drives, scripted ETH chain) plus the two
controls this row needs: rows carry ``ait_block_height`` and the AIT-side
burn-block fetch is stubbed — the burn time and the ETH chain time are
independent clocks here exactly as in production.
"""

from __future__ import annotations

import time
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

import pytest

from wallet_app.bridge.bridge_db import init_db, insert_withdrawal, get_withdrawal_by_ait_tx_hash

TEST_ETH_PRIVATE_KEY = "0x" + "11" * 32
TEST_ETH_ADDRESS = "0x19E7E376E7C213B7E7e7e46cc70A5dD086DAff2A"
DEST = "0x2222222222222222222222222222222222222222"
OTHER_DEST = "0x3333333333333333333333333333333333333333"
AMOUNT_ETH = Decimal("0.001")
AMOUNT_WEI = 10**15
TXHASH = "0xa" * 64


@pytest.fixture
def monitor_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Mirror of the withdraw-monitor harness environment."""
    db_path = tmp_path / "bridge.db"
    monkeypatch.setenv("ETH_WALLET_ADDRESS", TEST_ETH_ADDRESS)
    monkeypatch.setenv("ETH_WALLET_PRIVATE_KEY", TEST_ETH_PRIVATE_KEY)
    monkeypatch.setenv("GENESIS_WALLET_ADDRESS", TEST_ETH_ADDRESS)
    monkeypatch.setenv("GENESIS_WALLET_PRIVATE_KEY", TEST_ETH_PRIVATE_KEY)
    monkeypatch.setenv("BRIDGE_ADMIN_PRIVATE_KEY", TEST_ETH_PRIVATE_KEY)
    monkeypatch.setenv("ETH_RPC_URL", "http://localhost:0")
    monkeypatch.setenv("BLOCKCHAIN_MODE", "hub")

    with patch("wallet_app.bridge.bridge_db.DB_PATH", str(db_path)):
        init_db()
        from wallet_app.bridge import bridge_withdraw_monitor as monitor

        monkeypatch.setattr(monitor, "ETH_WALLET_ADDRESS", TEST_ETH_ADDRESS)
        monkeypatch.setattr(monitor, "ETH_WALLET_PRIVATE_KEY", TEST_ETH_PRIVATE_KEY)
        monkeypatch.setattr(monitor, "GENESIS_WALLET_ADDRESS", TEST_ETH_ADDRESS)
        monkeypatch.setattr(monitor, "GENESIS_WALLET_PRIVATE_KEY", TEST_ETH_PRIVATE_KEY)
        monkeypatch.setattr(monitor, "ETH_WITHDRAW_GAS", "100000")
        yield monitor


def _block_ts(state, num: int) -> int:
    """Position-derived chain time: head is now-ish, 12s spacing — the same
    deterministic shape the #5092 harness uses, so a scan walk always
    terminates backwards in time."""
    return int(time.time()) - (state["head"] - num) * 12


def _scripted_block(state, params):
    num = int(params[0], 16)
    blk = state["blocks"].get(num)
    if blk is None:
        return {"timestamp": hex(_block_ts(state, num)), "transactions": []}
    return {
        "timestamp": hex(blk.get("timestamp", _block_ts(state, num))),
        "transactions": blk.get("transactions", []),
    }


def _make_eth_rpc(state):
    async def _eth_rpc(method: str, params: list):
        if method == "eth_blockNumber":
            return hex(state["head"])
        if method == "eth_getTransactionReceipt":
            return state["receipts"].get(params[0])
        if method == "eth_estimateGas":
            return hex(21_000)
        if method == "eth_getTransactionCount":
            return hex(7)
        if method != "eth_getBlockByNumber":
            raise AssertionError(f"unexpected eth_rpc call {method}")
        return _scripted_block(state, params)

    return _eth_rpc


@pytest.fixture
def driven(monitor_env, monkeypatch):
    """A fully-stubbed release drive: balance/gas/nonce/broadcast plus a
    scriptable eth chain, plus the AIT-side burn-block fetch seam —
    ``burn_blocks`` maps height -> iso timestamp exactly as the node
    reports it."""
    state = {
        "eth_sends": [],
        "blocks": {},
        "receipts": {},
        "burn_blocks": {},  # ait height -> iso8601 timestamp string
        "head": 1000,
        "rpc_errors": False,
    }

    async def _coro(value):
        return value

    monkeypatch.setattr(monitor_env, "_eth_balance", lambda address: _coro(Decimal("0.1")))
    monkeypatch.setattr(monitor_env, "_eth_gas_price", lambda: _coro(1_000_000_000))

    async def _nonce(address):
        return 7

    async def _broadcast(raw: str) -> str:
        state["eth_sends"].append(raw)
        return "0xeth_release_tx"

    async def _burn_block(height: int):
        ts = state["burn_blocks"].get(int(height))
        if ts is None:
            return None
        return {"timestamp": ts, "hash": "0x" + "ab" * 32}

    monkeypatch.setattr(monitor_env, "_eth_nonce", _nonce)
    monkeypatch.setattr(monitor_env, "_broadcast_release_tx", _broadcast)
    monkeypatch.setattr(monitor_env, "_eth_rpc", _make_eth_rpc(state))

    from wallet_app.bridge import sell_escrow_monitor as sellmon

    monkeypatch.setattr(sellmon, "_fetch_block_by_height", _burn_block)
    return state


@pytest.fixture(autouse=True)
def _restore_era(monkeypatch):
    """Position this file's scenarios in the restore era, explicitly.

    A restore-scan pin is only meaningful when the burn predates the
    service start: post-start, this instance witnessed the burn itself and
    there is no dead-timeline ambiguity for the scan to resolve — #5202's
    era skip correctly declines the scan entirely. The suite-wide conftest
    positions every test in NORMAL operation (service start now-2h), which
    flips a burn scripted at now-35min into the post-start era — the exact
    mechanism of the composition kickback. These pins therefore pin the
    era themselves, through the module's own endorsed seam ("Window pins
    override the endpoints in-test"): service start ten minutes back puts
    every 35-minute burn scenario before it, where a restore scenario
    belongs. The post-start composition case is pinned explicitly in p9.
    """
    import time

    from wallet_app.bridge import bridge_restore_window as brw

    monkeypatch.setattr(brw, "_SERVICE_START_TS", time.time() - 600)


def _iso(ts: float) -> str:
    """The node's block timestamp spelling — iso8601 utc, the shape
    parse_stored reads."""
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(ts))


def _payment_tx(to: str = DEST, value: int = AMOUNT_WEI, tx_hash: str = "0xpaid", sender: str = TEST_ETH_ADDRESS) -> dict:
    return {
        "hash": tx_hash,
        "from": sender,
        "to": to,
        "value": hex(value),
        "nonce": hex(3),
    }


def _seed(amount: Decimal = AMOUNT_ETH, *, ait_block_height: int | None = None, tx_hash: str = TXHASH) -> str:
    insert_withdrawal(
        ait_tx_hash=tx_hash,
        from_address="0x1111111111111111111111111111111111111111",
        eth_address=DEST,
        amount_ait=Decimal("10"),
        fee_ait=Decimal("0.05"),
        net_ait=Decimal("9.95"),
        amount_eth=amount,
        ait_block_height=ait_block_height,
    )
    return tx_hash


async def _release(monitor_env, ait_tx_hash: str, amount: Decimal = AMOUNT_ETH):
    return await monitor_env._release_eth_for_withdrawal(
        withdrawal_id="w1",
        ait_tx_hash=ait_tx_hash,
        eth_address=DEST,
        amount_eth=amount,
        expected_statuses={"pending"},
    )


def _payment_at(state, *, age_seconds: int, value: int = AMOUNT_WEI, tx_hash: str = "0xpaid", to: str = DEST) -> int:
    """Script one sealed payment whose block time is exactly age_seconds
    old — the block number is derived from the chain's 12s spacing so the
    chain stays time-ordered honestly."""
    now = int(time.time())
    pay_ts = now - age_seconds
    num = state["head"] - (age_seconds // 12) - 1
    state["blocks"][num] = {"timestamp": pay_ts, "transactions": [_payment_tx(to=to, value=value, tx_hash=tx_hash)]}
    state["receipts"][tx_hash] = {"status": "0x1"}
    return pay_ts


def _assert_held(state, tx_hash: str = TXHASH) -> None:
    row = get_withdrawal_by_ait_tx_hash(tx_hash)
    assert state["eth_sends"] == [], (
        f"DOUBLE PAYMENT — release broadcast although the payment is on chain: {state['eth_sends']}"
    )
    assert row["status"] == "needs_review_release", f"the row must hold for the operator, got {row['status']}"


def _assert_proceeds(state, tx_hash: str = TXHASH) -> None:
    assert len(state["eth_sends"]) == 1, f"a clean release must sign exactly once — sends {state['eth_sends']}"


@pytest.mark.asyncio
async def test_p1_price_moved_payment_holds(monitor_env, driven):
    """The auditor's matrix row 3 verbatim: the payment sealed 30 minutes
    ago at the ORIGINAL price; the restored row is priced at today's
    moved price. The scan must hold — a payment to the same receiver with
    another amount is hold evidence, never invisible."""
    now = time.time()
    _seed(amount=Decimal("0.0009"), ait_block_height=50)  # today's re-priced amount
    driven["burn_blocks"][50] = _iso(now - 35 * 60)  # the burn preceded the payment, as it must
    _payment_at(driven, age_seconds=30 * 60, value=AMOUNT_WEI)  # the ORIGINAL amount — different
    from wallet_app.bridge.bridge_release_gate import ReserveHeldError

    with pytest.raises(ReserveHeldError):
        await _release(monitor_env, TXHASH, amount=Decimal("0.0009"))
    _assert_held(driven)


@pytest.mark.asyncio
async def test_p2_two_hour_old_payment_holds(monitor_env, driven):
    """The auditor's matrix row 4 verbatim: the payment sealed 120 minutes
    ago at the same price. The row was created at the restore — a
    creation-anchored horizon never sees it. The horizon must start at
    the withdrawal's AIT block time."""
    now = time.time()
    _seed(ait_block_height=50)
    driven["burn_blocks"][50] = _iso(now - 125 * 60)
    _payment_at(driven, age_seconds=120 * 60)
    from wallet_app.bridge.bridge_release_gate import ReserveHeldError

    with pytest.raises(ReserveHeldError):
        await _release(monitor_env, TXHASH)
    _assert_held(driven)


@pytest.mark.asyncio
async def test_p3_recent_same_price_payment_holds_control(monitor_env, driven):
    """The auditor's control row 1: 30 minutes old, same price — held in
    every era. The regression guard: the re-anchored scan must not lose
    what the creation-anchored scan caught."""
    now = time.time()
    _seed(ait_block_height=50)
    driven["burn_blocks"][50] = _iso(now - 35 * 60)
    _payment_at(driven, age_seconds=30 * 60)
    from wallet_app.bridge.bridge_release_gate import ReserveHeldError

    with pytest.raises(ReserveHeldError):
        await _release(monitor_env, TXHASH)
    _assert_held(driven)


@pytest.mark.asyncio
async def test_p4_excluded_attributed_payment_does_not_hold(monitor_env, driven):
    """The widening discipline pin: a same-recipient ANY-amount payment
    the ledger already attributes (another withdrawal's recorded release)
    is explained, never evidence — the any-amount scan must not turn the
    exclusion set into a false-hold machine."""
    now = time.time()
    _seed(ait_block_height=50)
    driven["burn_blocks"][50] = _iso(now - 35 * 60)
    # another withdrawal row, already paid — its hash is attributed
    insert_withdrawal(
        ait_tx_hash="0xb" * 64,
        from_address="0x1111111111111111111111111111111111111111",
        eth_address=DEST,
        amount_ait=Decimal("5"),
        fee_ait=Decimal("0.05"),
        net_ait=Decimal("4.95"),
        amount_eth=Decimal("0.0005"),
        status="sent",
    )
    from wallet_app.bridge.bridge_db import _connect_db

    conn = _connect_db()
    conn.execute("UPDATE eth_withdrawals SET eth_tx_hash = '0xattributed' WHERE ait_tx_hash = ?", ("0xb" * 64,))  # nosec
    conn.commit()
    conn.close()
    _payment_at(driven, age_seconds=20 * 60, value=5 * 10**14, tx_hash="0xattributed")
    await _release(monitor_env, TXHASH)
    _assert_proceeds(driven)


@pytest.mark.asyncio
async def test_p5_payment_to_other_recipient_does_not_hold(monitor_env, driven):
    """Precision control: a payment to a DIFFERENT recipient is never this
    row's evidence — the release proceeds."""
    now = time.time()
    _seed(ait_block_height=50)
    driven["burn_blocks"][50] = _iso(now - 35 * 60)
    _payment_at(driven, age_seconds=20 * 60, to=OTHER_DEST)
    await _release(monitor_env, TXHASH)
    _assert_proceeds(driven)


@pytest.mark.asyncio
async def test_p6_clean_chain_release_proceeds(monitor_env, driven):
    """Control: nothing on chain — the release signs. Also the termination
    witness: the burn-anchored walk completes inside the harness chain."""
    now = time.time()
    _seed(ait_block_height=50)
    driven["burn_blocks"][50] = _iso(now - 35 * 60)
    await _release(monitor_env, TXHASH)
    _assert_proceeds(driven)


@pytest.mark.asyncio
async def test_p7_row_without_burn_height_scans_to_genesis(monitor_env, driven):
    """The fallback pin: a row that carries no ait_block_height cannot
    anchor the horizon at all — the scan must run to the bottom of the
    reachable chain (cap-hit holds in production exactly as a found
    payment does), never fall back to the creation-time horizon that is
    the defect shape."""
    _seed(ait_block_height=None)  # legacy shape — nothing to anchor on
    _payment_at(driven, age_seconds=120 * 60)
    from wallet_app.bridge.bridge_release_gate import ReserveHeldError

    with pytest.raises(ReserveHeldError):
        await _release(monitor_env, TXHASH)
    _assert_held(driven)


@pytest.mark.asyncio
async def test_p8_mismatched_amount_hold_discloses_the_amount(monitor_env, driven):
    """Operator visibility: a price-moved hold must say WHY on the row —
    the found payment and that its amount differs from the row's, so the
    reconciliation does not start from zero."""
    now = time.time()
    _seed(amount=Decimal("0.0009"), ait_block_height=50)
    driven["burn_blocks"][50] = _iso(now - 35 * 60)
    _payment_at(driven, age_seconds=30 * 60, value=AMOUNT_WEI)
    from wallet_app.bridge.bridge_release_gate import ReserveHeldError

    with pytest.raises(ReserveHeldError):
        await _release(monitor_env, TXHASH, amount=Decimal("0.0009"))
    row = get_withdrawal_by_ait_tx_hash(TXHASH)
    error = str(row.get("error") or "")
    assert "0xpaid" in error, f"the hold must name the found payment — error={error!r}"


@pytest.mark.asyncio
async def test_p9_post_start_burn_skips_the_scan_composition_record(monitor_env, driven):
    """The composition record the kickback asked for, explicit rather than
    accidental: with the burn sealed AFTER this service started (here the
    burn is 5 minutes old against the fixture's 10-minute start), #5202's
    era skip applies — the sale did not exist while any dead timeline
    lived, so the scan stands down even with an unexplained payment on
    chain, and the release proceeds. This is the auditor-endorsed trade:
    post-start burns carry no restore ambiguity. The restore-era cases —
    the scan's actual prey — are the rest of this file."""
    now = time.time()
    _seed(ait_block_height=50)
    driven["burn_blocks"][50] = _iso(now - 5 * 60)
    _payment_at(driven, age_seconds=4 * 60)
    await _release(monitor_env, TXHASH)
    _assert_proceeds(driven)
