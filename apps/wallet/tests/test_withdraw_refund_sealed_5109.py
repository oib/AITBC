"""#5109 pins — 'refunded' means sealed, never admitted.

The audit repro: ``_refund_withdrawal`` writes ``refunded`` right after
the submit — as soon as the node takes the refund into its pool. If that
transaction is dropped, the user has neither ETH nor AIT, and both the
automatic pass (which reads only pre-refund statuses) and the operator's
refund-retry (which refuses 'refunded' rows) decline to send it again.

The fix: the broadcast writes nothing — the row keeps its resumable
status and its stored intent, so the resume pass re-enters, re-sends
exactly the stored envelope bytes (a byte-identical re-send can never
double-pay), and adopts as 'refunded' only when the chain proves the
envelope SEALED. The operator lane's mempool-hit probe adoption gets
the same correction: a pooled refund is adopted as the row's intent,
never as a completed refund.

Done when (byte-for-byte): a refund dropped from the pool is sent again
by the resume pass with the same hash, and 'refunded' means sealed.
"""

from __future__ import annotations


import pytest

from wallet_app.bridge.bridge_db_withdrawals import get_withdrawal_by_ait_tx_hash as get

from apps.wallet.tests.test_bridge_withdraw_monitor import monitor_env as _imported_monitor_env
from apps.wallet.tests.test_withdraw_over_cap_4234 import HASH, OVER_CAP_ETH, _no_exchange_db, _withdrawal
from apps.wallet.tests.test_withdraw_refund_resume_5011 import Node, _h

monitor_env = _imported_monitor_env


@pytest.fixture
def node(monitor_env, monkeypatch, tmp_path):
    _no_exchange_db(tmp_path, monkeypatch)
    monkeypatch.setenv("CHAIN_ID", "test-chain")
    n = Node()
    monkeypatch.setattr("wallet_app.bridge.bridge_refund.httpx.AsyncClient", n.client())
    return n


def _over_cap(status: str = "pending") -> None:
    _withdrawal(OVER_CAP_ETH, status=status)


@pytest.mark.asyncio
async def test_dropped_refund_resent_by_resume_with_same_hash(monitor_env, node):
    """The audit's done-when half one, byte-for-byte: the refund is admitted
    to the pool and then dropped — the resume pass sends it again with the
    same hash. Pre-fix the row is already 'refunded' after the first pass
    and no pass ever looks at it again."""
    _over_cap(status="pending")
    await monitor_env._drain_pending_releases()
    first = get(HASH)
    assert first["refund_tx_hash"]
    first_hash = first["refund_tx_hash"]
    first_envelope_posts = list(node.mempool.values())
    assert len(first_envelope_posts) == 1

    # the drop: the pool loses the refund before it seals
    node.mempool.clear()

    for _ in range(3):
        await monitor_env._resume_interrupted_refunds(1000)
        await monitor_env._drain_pending_releases()

    get(HASH)
    posts = list(node.mempool.values())
    assert posts, "the dropped refund was never re-sent — the audit's exact hole"
    hashes = {_h(p) for p in posts}
    nonces = {p["nonce"] for p in posts}
    assert hashes == {first_hash}  # re-sent with the SAME hash
    assert len(nonces) == 1  # never a second signature


@pytest.mark.asyncio
async def test_refunded_means_sealed(monitor_env, node):
    """The audit's done-when half two: admission alone must never write
    'refunded' — the status appears only after the envelope seals."""
    _over_cap(status="pending")
    await monitor_env._drain_pending_releases()
    row = get(HASH)
    assert list(node.mempool.values()), "the refund should be pooled after the first pass"
    assert row["status"] != "refunded", "refunded written on admission — the audit's exact defect"
    assert row["refund_tx_hash"]  # the intent is there — the row is in flight, not lost

    # in-flight passes re-drive but never complete
    await monitor_env._resume_interrupted_refunds(1000)
    assert get(HASH)["status"] != "refunded"

    # the seal is what completes the refund
    node.seal_all()
    await monitor_env._resume_interrupted_refunds(1000)
    row = get(HASH)
    assert row["status"] == "refunded"
    assert row["refund_tx_hash"]


@pytest.mark.asyncio
async def test_inflight_row_stays_in_resume_selection(monitor_env, node):
    """The resume-list membership the audit wants: while the refund is
    pooled the row must keep re-entering the finish path — observable as
    the envelope being re-POSTed (a chain-side no-op) on every pass."""
    _over_cap(status="pending")
    await monitor_env._drain_pending_releases()
    first_hash = get(HASH)["refund_tx_hash"]

    # drop and re-drive twice: each pass re-sends the identical bytes
    node.mempool.clear()
    await monitor_env._resume_interrupted_refunds(1000)
    assert list(node.mempool.values()), "first re-drive did not re-send"
    node.mempool.clear()
    await monitor_env._resume_interrupted_refunds(1000)
    posts = list(node.mempool.values())
    assert posts, "second re-drive did not re-send — the row fell out of the resume list"
    assert {_h(p) for p in posts} == {first_hash}


@pytest.mark.asyncio
async def test_sealed_during_inflight_adopts_without_repost(monitor_env, node):
    """CONTROL (behavior preserved): the envelope sealing before the next
    pass is adopted with no second POST — the #5011 invariant."""
    _over_cap(status="pending")
    await monitor_env._drain_pending_releases()
    node.seal_all()
    posts_before = len(node.sealed)

    await monitor_env._resume_interrupted_refunds(1000)
    row = get(HASH)
    assert row["status"] == "refunded"
    assert len(node.mempool) == 0
    assert len(node.sealed) == posts_before


@pytest.mark.asyncio
async def test_rejected_envelope_still_left_for_operator(monitor_env, node, monkeypatch):
    """CONTROL (passes either way): a durably rejected envelope is never
    finished blind — the row waits for the probe-driven operator lane.
    Set up premise-independently (a hash-only intent row, the p4 shape)
    so the invariant holds under both admission semantics."""
    from wallet_app.bridge import bridge_db

    recorded = "0x" + "42" * 32
    _withdrawal(OVER_CAP_ETH, status="failed")
    bridge_db.update_withdrawal_status(HASH, "failed", refund_tx_hash=recorded, expected_statuses={"failed"})

    import wallet_app.bridge.bridge_withdraw_monitor as wdm

    orig_fetch = wdm._fetch_withdraw_tx

    async def rejected_fetch(tx_hash, *a, **k):
        if tx_hash == recorded:
            return {"tx_hash": recorded, "status": "rejected", "block_height": 100}
        return await orig_fetch(tx_hash, *a, **k)

    monkeypatch.setattr(wdm, "_fetch_withdraw_tx", rejected_fetch)
    await monitor_env._resume_interrupted_refunds(1000)

    row = get(HASH)
    assert row["status"] != "refunded"
    assert list(node.mempool.values()) == []  # nothing re-sent, nothing signed
