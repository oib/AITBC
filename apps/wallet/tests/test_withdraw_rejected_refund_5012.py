"""Pins for AUDIT-WALLET-WITHDRAW-TIP-REJECT-REFUND-1 (#5027) and
AUDIT-WALLET-WITHDRAW-REJECTED-REFUND-LOST-1 (#5012).

#5027: a withdrawal rejected at scan time (bad eth_address / below the
minimum) is refunded INLINE, straight from the newest block — before the
WITHDRAW_SEAL_DEPTH gate and before the canonical re-check every other
release path honors (#1268/#1269). A reorg that un-seals the burn after
the refund leaves the user with both the original AIT and the refund.

#5012: the rejection insert and the refund are one logical operation but
two physical steps. A stop between them leaves a 'rejected' row carrying
no refund intent; the dedupe path counts the burn as a duplicate forever
and refund-retry accepts only 'failed' rows — the AIT is gone with no
operator recovery.

The fix makes the refund a pass-driven, proof-gated consequence of the
row: a 'rejected' row refunds only once its burn is proven deep in the
canonical chain, exactly once, wherever the stop happened:

- P1: a tip rejection sends NOTHING until depth+canonical, then refunds once.
- P2: a deep rejection refunds through the pass, not inline at insert.
- P3: a burn that vanishes from the canonical chain is never refunded.
- P4: a burn re-sealed elsewhere restarts its depth wait at the new height.
- P5: dust rejections (below the refund fee) are never refunded (control —
  passes pre- and post-fix).
- P6: #5012 — a 'rejected' row whose refund never started (no intent) is
  driven to exactly one refund by the pass.
- P7: even the interrupted refund waits for the depth proof — resumption
  never weakens the finality gate.
- P8: a 'rejected' row interrupted mid-broadcast finishes byte-identical
  through the real finish machinery — exactly one envelope ever exists.
"""

from __future__ import annotations

import pytest

from wallet_app.bridge.bridge_db import insert_withdrawal, update_withdrawal_status
from wallet_app.bridge.bridge_db_withdrawals import get_withdrawal_by_ait_tx_hash as get
from apps.wallet.tests.test_bridge_withdraw_monitor import (
    TestWithdrawSealDepth as _SealDepth,
)
from apps.wallet.tests.test_bridge_withdraw_monitor import monitor_env as _imported_monitor_env

# pytest registers a fixture under its module-attribute name: rebind the
# imported fixture so it collects under its own name here (a plain
# ``import monitor_env`` collides with every test parameter for ruff F811).
monitor_env = _imported_monitor_env
from apps.wallet.tests.test_withdraw_refund_resume_5011 import node as _imported_node  # noqa: E402

node = _imported_node

DEPTH = 3


def _wire(monitor_env, monkeypatch, head):
    """Poll path with a mutable head, recording refund stub, empty scan."""
    monkeypatch.setattr(monitor_env, "BRIDGE_ENABLED", True)
    monkeypatch.setattr(monitor_env, "WITHDRAW_ENABLED", True)
    monkeypatch.setattr(monitor_env, "WITHDRAW_SEAL_DEPTH", DEPTH)
    state = {"head": head}

    async def _resume():
        return {"completed": 0, "failed": 0, "parked": 0, "still_open": 0}

    async def _head():
        return state["head"]

    async def _price(gross):
        from decimal import Decimal

        return {"amount_eth": Decimal("0.001"), "fee_ait": Decimal("0.05"), "net_ait": gross - Decimal("0.05")}

    monkeypatch.setattr(monitor_env, "_resume_unfinished_releases", _resume)
    monkeypatch.setattr(monitor_env, "_fetch_chain_head_height", _head)
    monkeypatch.setattr(monitor_env, "calculate_eth_amount", _price)

    refunds = []

    async def _refund(h, user, gross, reason, **kw):
        refunds.append(h)
        update_withdrawal_status(h, "refunded", refund_tx_hash="0x" + "dd" * 32, error="")

    monkeypatch.setattr(monitor_env, "_refund_withdrawal", _refund)
    return state, refunds


def _scan(monitor_env, monkeypatch, txs):
    async def _fetch(before_id=None):
        return txs if before_id is None else []

    monkeypatch.setattr(monitor_env, "get_bridge_withdraw_transactions", _fetch)


def _canonical(monitor_env, monkeypatch, view):
    """view: callable(tx_hash) -> dict|None — the canonical chain answer."""

    async def _fetch(h):
        return view(h)

    monkeypatch.setattr(monitor_env, "_fetch_withdraw_tx", _fetch)


def _confirmed(height):
    return {"block_height": height, "block_hash": "0x" + "ab" * 32, "status": "confirmed"}


@pytest.mark.asyncio
async def test_p1_tip_rejection_sends_nothing_until_deep_then_once(monitor_env, monkeypatch):
    """#5027 headline: a bad-address withdraw sealed in the tip block must
    send nothing until it is WITHDRAW_SEAL_DEPTH deep and still canonical."""
    state, refunds = _wire(monitor_env, monkeypatch, head=1000)
    tx = _SealDepth()._tx(1, 1000, eth_address="not-an-address")
    _scan(monitor_env, monkeypatch, [tx])
    _canonical(monitor_env, monkeypatch, lambda h: _confirmed(1000))

    await monitor_env.poll_withdrawals_once()
    row = get(tx["tx_hash"])
    assert row is not None and row["status"] == "rejected"
    assert refunds == [], "a tip-block rejection refunded before the depth gate"

    await monitor_env.poll_withdrawals_once()
    assert refunds == [], "still shallow — nothing may leave"

    # Head moves past the depth horizon; the burn is still canonical.
    state["head"] = 1004  # 1004 - 1000 = 4 >= DEPTH
    await monitor_env.poll_withdrawals_once()
    assert len(refunds) == 1, "deep + canonical: exactly one refund"
    assert get(tx["tx_hash"])["status"] == "refunded"

    # No further poll ever re-refunds.
    await monitor_env.poll_withdrawals_once()
    assert len(refunds) == 1


@pytest.mark.asyncio
async def test_p2_deep_rejection_refunds_through_pass_not_inline(monitor_env, monkeypatch):
    """A rejection discovered already-deep is not refunded inside the scan
    that inserts it — the refund is the pass's proof-gated consequence."""
    state, refunds = _wire(monitor_env, monkeypatch, head=1000)
    tx = _SealDepth()._tx(1, 500, eth_address="not-an-address")
    _scan(monitor_env, monkeypatch, [tx])
    _canonical(monitor_env, monkeypatch, lambda h: _confirmed(500))

    await monitor_env.poll_withdrawals_once()
    row = get(tx["tx_hash"])
    assert row is not None and row["status"] == "rejected"
    assert refunds == [], "the scan must not refund inline even when deep"

    await monitor_env.poll_withdrawals_once()
    assert len(refunds) == 1
    assert get(tx["tx_hash"])["status"] == "refunded"


@pytest.mark.asyncio
async def test_p3_canonical_vanished_burn_never_refunded(monitor_env, monkeypatch):
    """A burn the chain no longer seals never earns a refund — the reorg
    un-burned the AIT; refunding would pay the user twice."""
    state, refunds = _wire(monitor_env, monkeypatch, head=1000)
    tx = _SealDepth()._tx(1, 500, eth_address="not-an-address")
    _scan(monitor_env, monkeypatch, [tx])
    _canonical(monitor_env, monkeypatch, lambda h: None)  # 404 — gone

    for _ in range(3):
        await monitor_env.poll_withdrawals_once()
    assert refunds == []
    assert get(tx["tx_hash"])["status"] == "rejected"


@pytest.mark.asyncio
async def test_p4_resealed_burn_restarts_depth_wait(monitor_env, monkeypatch):
    """The burn re-seals at a new height: the depth wait restarts at the
    canonical position — the originally scanned depth proves nothing."""
    state, refunds = _wire(monitor_env, monkeypatch, head=1000)
    tx = _SealDepth()._tx(1, 500, eth_address="not-an-address")
    _scan(monitor_env, monkeypatch, [tx])
    _canonical(monitor_env, monkeypatch, lambda h: _confirmed(999))  # re-sealed shallow

    await monitor_env.poll_withdrawals_once()
    await monitor_env.poll_withdrawals_once()
    assert refunds == [], "re-sealed at 999 with head 1000 — shallow, nothing may leave"

    state["head"] = 1003  # 1003 - 999 = 4 >= DEPTH
    await monitor_env.poll_withdrawals_once()
    assert len(refunds) == 1
    row = get(tx["tx_hash"])
    assert row["status"] == "refunded"
    assert row["ait_block_height"] == 999, "bookkeeping follows the canonical seal"


@pytest.mark.asyncio
async def test_p5_dust_rejection_never_refunded_control(monitor_env, monkeypatch):
    """Control, correct both ways: below the refund fee the burn is a
    deliberate write-off — deep or not, nothing is ever refunded."""
    state, refunds = _wire(monitor_env, monkeypatch, head=1000)
    tx = _SealDepth()._tx(1, 500, eth_address="not-an-address", value=1000)  # ~0.000028 AIT < 0.01 AIT refund fee
    _scan(monitor_env, monkeypatch, [tx])
    _canonical(monitor_env, monkeypatch, lambda h: _confirmed(500))

    for _ in range(3):
        await monitor_env.poll_withdrawals_once()
    assert refunds == []
    assert get(tx["tx_hash"])["status"] == "rejected"


@pytest.mark.asyncio
async def test_p6_stop_before_refund_resumed_by_pass(monitor_env, monkeypatch):
    """#5012 headline: a 'rejected' row whose refund never started — the
    stop between insert and refund — is driven to exactly one refund."""
    state, refunds = _wire(monitor_env, monkeypatch, head=1000)
    _scan(monitor_env, monkeypatch, [])
    _canonical(monitor_env, monkeypatch, lambda h: _confirmed(500))

    # The crashed-first-poll shape: row ledgered, no intent, no refund.
    from decimal import Decimal

    insert_withdrawal(
        ait_tx_hash="0x" + "42" * 32,
        from_address="0x" + "11" * 20,
        eth_address="0x" + "22" * 20,
        amount_ait=Decimal("10"),
        fee_ait=Decimal("0"),
        net_ait=Decimal("10"),
        amount_eth=Decimal("0"),
        status="rejected",
        error="invalid eth_address 'not-an-address'",
        ait_block_height=500,
        ait_block_hash="0x" + "ab" * 32,
    )

    await monitor_env.poll_withdrawals_once()
    assert len(refunds) == 1, "the pass owes the interrupted refund"
    assert get("0x" + "42" * 32)["status"] == "refunded"

    await monitor_env.poll_withdrawals_once()
    assert len(refunds) == 1, "exactly once — no second refund ever"


@pytest.mark.asyncio
async def test_p7_shallow_stop_waits_for_depth(monitor_env, monkeypatch):
    """#5012 + #5027 together: even the interrupted refund waits for the
    depth proof — resumption never weakens the finality gate."""
    state, refunds = _wire(monitor_env, monkeypatch, head=1000)
    _scan(monitor_env, monkeypatch, [])
    _canonical(monitor_env, monkeypatch, lambda h: _confirmed(999))

    from decimal import Decimal

    insert_withdrawal(
        ait_tx_hash="0x" + "42" * 32,
        from_address="0x" + "11" * 20,
        eth_address="0x" + "22" * 20,
        amount_ait=Decimal("10"),
        fee_ait=Decimal("0"),
        net_ait=Decimal("10"),
        amount_eth=Decimal("0"),
        status="rejected",
        error="below MIN_AIT_WITHDRAW",
        ait_block_height=999,
        ait_block_hash="0x" + "ab" * 32,
    )

    await monitor_env.poll_withdrawals_once()
    assert refunds == [], "interrupted or not — shallow means nothing leaves"

    state["head"] = 1003
    await monitor_env.poll_withdrawals_once()
    assert len(refunds) == 1


@pytest.mark.asyncio
async def test_p8_rejected_row_mid_broadcast_finishes_byte_identical(monitor_env, node, monkeypatch):
    """#5012 end to end: the stop lands INSIDE the refund (after the node
    accepted the POST). The row is 'rejected' carrying the persisted intent;
    the pass finishes exactly that envelope — never a second signature."""
    from apps.wallet.tests.test_withdraw_over_cap_4234 import HASH, OVER_CAP_ETH, _withdrawal

    _withdrawal(OVER_CAP_ETH, status="rejected")
    # The burn itself is sealed deep in the canonical chain.
    node.sealed[HASH] = {"tx_hash": HASH, "status": "confirmed"}
    node.kill = True

    from apps.wallet.tests.test_withdraw_refund_resume_5011 import Kill

    with pytest.raises(Kill):  # the simulated process kill mid-POST
        await monitor_env._resume_interrupted_refunds(1000)

    mid = get(HASH)
    first = [dict(tx) for tx in node.mempool.values()]
    assert len(first) == 1, "exactly one refund envelope was broadcast before the stop"
    assert mid["refund_tx_hash"], "the intent landed before the POST"

    # Restart leg: finish must re-send the byte-identical envelope.
    await monitor_env._resume_interrupted_refunds(1000)
    second = [dict(tx) for tx in node.mempool.values()]
    assert len(second) == 1
    assert second[0] == first[0], "same nonce, same signature — never re-signed"

    # The envelope seals; the next pass probe-adopts it — no further posts.
    node.seal_all()
    await monitor_env._resume_interrupted_refunds(1000)
    assert get(HASH)["status"] == "refunded"
    assert len(list(node.mempool.values())) == 0
