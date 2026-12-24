"""#5092 AUDIT-WALLET-RESTORED-LEDGER-PAYS-AGAIN-1 — withdraw-lane ETH
first-release scan gate (audit case 1).

The defect verbatim: withdrawal missing from the older ledger → the ETH
release is sent twice. The restored row carries no intent, so nothing
local proves the original payment — the chain is the only truth. The
gate scans the ETH chain for a receipt-verified payment of exactly the
row's recipient+amount since the row's own creation horizon.
Recipient+amount evidence is HOLD-only, never adopt: the row parks
needs_review; inconclusive scans fail closed.

Harness: throwaway DB, direct ``_release_eth_for_withdrawal`` drives,
``_eth_rpc`` stubbed with scripted blocks/receipts.
"""

from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

import pytest

from wallet_app.bridge.bridge_db import init_db, insert_withdrawal, get_withdrawal_by_ait_tx_hash

TEST_ETH_PRIVATE_KEY = "0x" + "11" * 32
TEST_ETH_ADDRESS = "0x19E7E376E7C213B7E7e7e46cc70A5dD086DAff2A"
DEST = "0x2222222222222222222222222222222222222222"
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


def _make_eth_rpc(state):
    """Module-level rpc stub factory — branching stubs live at module level
    because c901 counts nested-function branches upward (the sell-harness
    pattern)."""

    async def _eth_rpc(method: str, params: list):
        if state["rpc_errors"]:
            raise RuntimeError("node unreachable")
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
        if state.get("block_fetch_errors"):
            raise RuntimeError("block fetch failed")
        return _scripted_block(state, params)

    return _eth_rpc


def _scripted_block(state, params):
    """One block lookup for the rpc stub — extracted for complexity."""
    num = int(params[0], 16)
    blk = state["blocks"].get(num)
    if blk is None:
        # unscripted blocks exist and are empty — the common case
        return {"timestamp": hex(_block_ts(state, num)), "transactions": []}
    return {
        "timestamp": hex(blk.get("timestamp", _block_ts(state, num))),
        "transactions": blk.get("transactions", []),
    }


@pytest.fixture
def driven(monitor_env, monkeypatch):
    """A fully-stubbed release drive: balance/gas/nonce/broadcast plus a
    scriptable eth_rpc block+receipt chain."""
    state = {
        "eth_sends": [],
        "blocks": {},  # number -> {"timestamp": int, "transactions": [...]}
        "receipts": {},  # tx hash -> receipt dict or None
        "head": 500,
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

    monkeypatch.setattr(monitor_env, "_eth_nonce", _nonce)
    monkeypatch.setattr(monitor_env, "_broadcast_release_tx", _broadcast)
    monkeypatch.setattr(monitor_env, "_eth_rpc", _make_eth_rpc(state))
    return state


def _block_ts(state, num: int) -> int:
    """Deterministic block timestamps: head is now-ish, 12s apart."""
    import time

    return int(time.time()) - (state["head"] - num) * 12


def _payment_tx(to: str = DEST, value: int = AMOUNT_WEI, tx_hash: str = "0xpaid", sender: str = TEST_ETH_ADDRESS) -> dict:
    return {
        "hash": tx_hash,
        "from": sender,
        "to": to,
        "value": hex(value),
        "nonce": hex(3),
    }


def _seed(monitor_env, amount: Decimal = AMOUNT_ETH) -> str:  # type: ignore[valid-type]
    insert_withdrawal(
        ait_tx_hash=TXHASH,
        from_address="0x1111111111111111111111111111111111111111",
        eth_address=DEST,
        amount_ait=Decimal("10"),
        fee_ait=Decimal("0.05"),
        net_ait=Decimal("9.95"),
        amount_eth=amount,
    )
    return TXHASH


async def _release(monitor_env, ait_tx_hash: str):
    return await monitor_env._release_eth_for_withdrawal(
        withdrawal_id="w1",
        ait_tx_hash=ait_tx_hash,
        eth_address=DEST,
        amount_eth=AMOUNT_ETH,
        expected_statuses={"pending"},
    )


@pytest.mark.asyncio
async def test_p1_sealed_payment_holds_never_repays(monitor_env, driven):
    """The case-1 defect verbatim: the original timeline's payment is
    sealed on chain. The restored row must NOT pay again — it holds
    needs_review_release with the restore-suspect alert."""
    _seed(monitor_env)
    driven["blocks"][499] = {"transactions": [_payment_tx()]}
    driven["receipts"]["0xpaid"] = {"status": "0x1"}
    from wallet_app.bridge.bridge_release_gate import ReserveHeldError

    with pytest.raises(ReserveHeldError):
        await _release(monitor_env, TXHASH)
    assert driven["eth_sends"] == [], (
        f"DOUBLE PAYMENT — release broadcast although the payment is sealed on chain: {driven['eth_sends']}"
    )
    row = get_withdrawal_by_ait_tx_hash(TXHASH)
    assert row["status"] == "needs_review_release", (
        f"the row must hold at the machine-terminal review status, got {row['status']} — "
        "plain needs_review is machine-owned: the resume pass resolves intent-less rows as "
        "never-broadcast and refunds them"
    )


@pytest.mark.asyncio
async def test_p2_scan_inconclusive_fails_closed(monitor_env, driven):
    """The scan cannot prove absence — never sign. The inconclusive verdict
    path: blocks are unreachable mid-scan although the head fetch worked."""
    _seed(monitor_env)
    driven["block_fetch_errors"] = True
    from wallet_app.bridge.bridge_float_reserve import ReserveUnknownError

    with pytest.raises(ReserveUnknownError):
        await _release(monitor_env, TXHASH)
    assert driven["eth_sends"] == [], "signed a release with the scan inconclusive — fail-open"
    row = get_withdrawal_by_ait_tx_hash(TXHASH)
    assert row["status"] == "pending", f"a transient scan failure must leave the row retryable, got {row['status']}"


@pytest.mark.asyncio
async def test_p11_rpc_unreachable_fails_closed(monitor_env, driven):
    """A totally unreachable node (even the head fetch raises) is the same
    fail-closed shape — the gate must never let an exception slip past as
    proof of absence."""
    _seed(monitor_env)
    driven["rpc_errors"] = True
    from wallet_app.bridge.bridge_float_reserve import ReserveUnknownError

    with pytest.raises(ReserveUnknownError):
        await _release(monitor_env, TXHASH)
    assert driven["eth_sends"] == []
    row = get_withdrawal_by_ait_tx_hash(TXHASH)
    assert row["status"] == "pending"


@pytest.mark.asyncio
async def test_p3_clean_chain_release_proceeds(monitor_env, driven):
    """Both-ways control: a genuine first release signs exactly once."""
    _seed(monitor_env)
    tx = await _release(monitor_env, TXHASH)
    assert tx
    assert len(driven["eth_sends"]) == 1, "a genuine first release must proceed"
    row = get_withdrawal_by_ait_tx_hash(TXHASH)
    assert row["status"] == "releasing"


@pytest.mark.asyncio
async def test_p4_reverted_match_does_not_hold(monitor_env, driven):
    """A matching tx that REVERTED moved no value — not payment evidence."""
    _seed(monitor_env)
    driven["blocks"][499] = {"transactions": [_payment_tx()]}
    driven["receipts"]["0xpaid"] = {"status": "0x0"}
    tx = await _release(monitor_env, TXHASH)
    assert tx
    assert len(driven["eth_sends"]) == 1


@pytest.mark.asyncio
async def test_p5_attributed_payment_is_explained_not_evidence(monitor_env, driven):
    """A matching hash the ledger already attributes to another row is
    explained — the exclusion set keeps it out of evidence."""
    _seed(monitor_env)
    # the ledger attributes 0xpaid to ANOTHER withdrawal (completed)
    insert_withdrawal(
        ait_tx_hash="0xb" * 64,
        from_address="0x3333333333333333333333333333333333333333",
        eth_address=DEST,
        amount_ait=Decimal("10"),
        fee_ait=Decimal("0.05"),
        net_ait=Decimal("9.95"),
        amount_eth=AMOUNT_ETH,
        status="completed",
    )
    from wallet_app.bridge.bridge_db import _connect_db

    conn = _connect_db()
    conn.execute("UPDATE eth_withdrawals SET eth_tx_hash = '0xpaid' WHERE ait_tx_hash = ?", ("0xb" * 64,))
    conn.commit()
    conn.close()
    driven["blocks"][499] = {"transactions": [_payment_tx()]}
    driven["receipts"]["0xpaid"] = {"status": "0x1"}
    tx = await _release(monitor_env, TXHASH)
    assert tx
    assert len(driven["eth_sends"]) == 1


@pytest.mark.asyncio
async def test_p6_payment_before_burn_margin_does_not_hold(monitor_env, driven, monkeypatch):
    """REPOSITIONED by #5200 — this pin asserted the creation-time horizon
    that was the defect ('older than the row's creation cannot be this
    row's payment'; a restored row is created NOW, so that horizon is
    blind exactly where it matters). The honest post-#5200 boundary: the
    horizon is the burn's chain-seal time minus the skew margin, and a
    payment older than THAT cannot be this withdrawal's — a payment can
    never precede the withdrawal's existence.

    Chain geometry, honestly laid out: the burn is 30 minutes old, so the
    horizon sits 90 minutes back; the harness chain spans 100 minutes at
    12s spacing. The scan terminates where block times cross the horizon
    (around block 50); the payment rides block 30 — inside the real
    scanned chain's range but BELOW the termination point, 64 minutes
    before the withdrawal existed. The scan never reaches it and the
    release proceeds — the exact boundary the horizon exists for."""
    import time as _time

    from wallet_app.bridge import sell_escrow_monitor as sellmon

    now = int(_time.time())
    burn_ts = now - 30 * 60

    async def _burn_block(height: int):
        return {"timestamp": _time.strftime("%Y-%m-%dT%H:%M:%S", _time.gmtime(burn_ts)), "hash": "0x" + "ab" * 32}

    monkeypatch.setattr(sellmon, "_fetch_block_by_height", _burn_block)
    insert_withdrawal(
        ait_tx_hash=TXHASH,
        from_address="0x1111111111111111111111111111111111111111",
        eth_address=DEST,
        amount_ait=Decimal("10"),
        fee_ait=Decimal("0.05"),
        net_ait=Decimal("9.95"),
        amount_eth=AMOUNT_ETH,
        ait_block_height=50,
    )
    # block 30's position-derived timestamp is ~94 minutes back — before
    # the 90-minute horizon, below the termination point near block 50
    driven["blocks"][30] = {"transactions": [_payment_tx()]}
    driven["receipts"]["0xpaid"] = {"status": "0x1"}
    tx = await _release(monitor_env, TXHASH)
    assert tx
    assert len(driven["eth_sends"]) == 1


@pytest.mark.asyncio
async def test_p7_cap_hit_holds_never_guesses(monitor_env, driven):
    """The horizon unreachable within the block cap — the row is too old
    for the automatic lane; held, never signed."""
    _seed(monitor_env)
    # make every block ancient so the horizon is never reached
    for n in range(driven["head"] - 20, driven["head"] + 1):
        driven["blocks"][n] = {"transactions": [], "timestamp": int(__import__("time").time()) + 3600}
    # rows created long ago relative to chain time: force created_at deep past
    from wallet_app.bridge.bridge_db import _connect_db

    conn = _connect_db()
    conn.execute("UPDATE eth_withdrawals SET created_at = '2001-09-09 01:46:40' WHERE ait_tx_hash = ?", (TXHASH,))
    conn.commit()
    conn.close()
    # tiny cap for the test
    from wallet_app.bridge import bridge_withdraw_shared

    orig = bridge_withdraw_shared._FIRST_RELEASE_SCAN_MAX_BLOCKS
    bridge_withdraw_shared._FIRST_RELEASE_SCAN_MAX_BLOCKS = 10
    try:
        from wallet_app.bridge.bridge_release_gate import ReserveHeldError

        with pytest.raises(ReserveHeldError):
            await _release(monitor_env, TXHASH)
    finally:
        bridge_withdraw_shared._FIRST_RELEASE_SCAN_MAX_BLOCKS = orig
    assert driven["eth_sends"] == []
    row = get_withdrawal_by_ait_tx_hash(TXHASH)
    assert row["status"] == "needs_review_release"


@pytest.mark.asyncio
async def test_p8_wrong_recipient_does_not_hold(monitor_env, driven):
    """A same-amount payment to a DIFFERENT recipient is not this row's
    payment — coincidence must never hold a genuine first release."""
    _seed(monitor_env)
    driven["blocks"][499] = {"transactions": [_payment_tx(to="0x9999999999999999999999999999999999999999")]}
    driven["receipts"]["0xpaid"] = {"status": "0x1"}
    tx = await _release(monitor_env, TXHASH)
    assert tx
    assert len(driven["eth_sends"]) == 1


@pytest.mark.asyncio
async def test_p10_wrong_amount_holds(monitor_env, driven):
    """INVERTED by #5200 — this pin asserted the pre-#5200 doctrine
    ('mismatched amounts can neither prove nor disprove') until the
    auditor demonstrated the inversion is the defect: the withdrawal is
    re-priced at release time, so the original payment's amount is
    whatever the price was THEN — exact-amount evidence is evaded by any
    price movement, and an unexplained same-recipient payment at ANY
    amount is hold evidence. Every legitimate one is in the exclusion
    set; what remains is never innocent enough to sign over."""
    _seed(monitor_env)
    driven["blocks"][499] = {"transactions": [_payment_tx(value=AMOUNT_WEI + 1)]}
    driven["receipts"]["0xpaid"] = {"status": "0x1"}
    from wallet_app.bridge.bridge_release_gate import ReserveHeldError

    with pytest.raises(ReserveHeldError):
        await _release(monitor_env, TXHASH)
    assert driven["eth_sends"] == [], (
        f"DOUBLE PAYMENT — signed over an unexplained same-recipient payment: {driven['eth_sends']}"
    )


@pytest.mark.asyncio
async def test_p9_operator_retry_path_not_gated(monitor_env, driven):
    """Control: the operator re-release path ('releasing_retry') carries
    its own proof machinery — the restore scan does not gate it."""
    _seed(monitor_env)
    driven["blocks"][499] = {"transactions": [_payment_tx()]}
    driven["receipts"]["0xpaid"] = {"status": "0x1"}
    tx = await monitor_env._release_eth_for_withdrawal(
        withdrawal_id="w1",
        ait_tx_hash=TXHASH,
        eth_address=DEST,
        amount_eth=AMOUNT_ETH,
        intent_status="releasing_retry",
        expected_statuses={"pending"},
    )
    assert tx
    assert len(driven["eth_sends"]) == 1, "the operator-deliberate path must stay open"


@pytest.mark.asyncio
async def test_p12_held_row_never_decays_to_refund(monitor_env, driven):
    """The decisive multi-pass pin: a scan-held withdrawal must be machine-
    terminal. Plain needs_review is resumable — the resume pass re-verifies
    it every poll, and an intent-less row composes as never-broadcast:
    proven absence "by construction" — true in one timeline, false across
    a restore — refunding the AIT on top of the original timeline's sealed
    ETH payment. needs_review_release is deliberately excluded from the
    resumable set: only an operator moves the row."""
    _seed(monitor_env)
    driven["blocks"][499] = {"transactions": [_payment_tx()]}
    driven["receipts"]["0xpaid"] = {"status": "0x1"}
    from wallet_app.bridge.bridge_release_gate import ReserveHeldError

    with pytest.raises(ReserveHeldError):
        await _release(monitor_env, TXHASH)
    row = get_withdrawal_by_ait_tx_hash(TXHASH)
    assert row["status"] == "needs_review_release", f"setup — the scan must hold the row, got {row['status']}"
    for pass_no in range(3):
        await monitor_env._resume_unfinished_releases()
        row = get_withdrawal_by_ait_tx_hash(TXHASH)
        assert row["status"] == "needs_review_release", (
            f"pass {pass_no + 1}: the held row decayed to {row['status']} — the machine must never touch it"
        )
        assert driven["eth_sends"] == [], f"pass {pass_no + 1}: double payment"
        # the refund leg is an AIT-chain send — the seed row must never
        # acquire a refund hash either
        assert not row.get("refund_tx_hash"), f"pass {pass_no + 1}: COMPOUND LOSS — refund written on a held row"
