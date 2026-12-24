"""#4428 pins: refund-retry's recorded-hash fallback must read chain status.

AUDIT-SWE-WITHDRAW-REFUND-RETRY-ADOPTS-REJECTED-1: ``_find_existing_refund``
adopted the row's ``refund_tx_hash`` on ANY 200 from ``/rpc/transaction`` —
but the node answers 200 for a durable ``rejected`` row and for a live
mempool entry too. A refund the chain rejected was written 'refunded' and
the user's burned AIT was never returned. Now: confirmed+sealed adopts,
rejected replaces (returns None), pending/unclassifiable refuses.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

RECIPIENT = "0x" + "cc" * 20
REFUND_HASH = "0x" + "dd" * 32


def _wdm_stub(monkeypatch, tx_view):
    """Minimal wdm namespace: empty mempool scan, scripted tx view."""
    from wallet_app.bridge import bridge_withdraw_monitor as wdm

    monkeypatch.setenv("CHAIN_ID", "test-chain")
    monkeypatch.setattr(wdm, "GENESIS_WALLET_ADDRESS", "0x" + "bb" * 20)
    monkeypatch.setattr(wdm, "BLOCKCHAIN_RPC_URL", "http://test-rpc")
    monkeypatch.setattr(wdm, "_REFUND_MEMPOOL_LIMIT", 100)

    async def _pending(*a, **kw):
        return [], None

    async def _fetch(hash):
        return tx_view

    monkeypatch.setattr(wdm, "pending_mempool_txs", _pending)
    monkeypatch.setattr(wdm, "_fetch_withdraw_tx", _fetch)
    return wdm


def _db(with_hash: bool = True):
    row = {
        "id": "w1",
        "ait_tx_hash": "0x" + "aa" * 32,
        "from_address": RECIPIENT,
        "amount_ait": "1.5",
        "status": "failed",
        "refund_tx_hash": REFUND_HASH if with_hash else None,
    }
    return SimpleNamespace(
        get_withdrawal_by_ait_tx_hash=lambda h: row,
        get_other_refund_tx_hashes=lambda h: set(),
        get_unresolved_withdrawals=lambda: [],
    )


@pytest.mark.asyncio
async def test_confirmed_sealed_hash_is_adopted(monkeypatch):
    """status=confirmed + block_height → adopt the recorded hash. #5109: the
    probe contract is (hash, sealed) — a confirmed-in-block match is the one
    shape that may adopt as 'refunded', so it reports sealed=True."""
    from wallet_app.bridge import withdraw_admin

    wdm = _wdm_stub(monkeypatch, {"status": "confirmed", "block_height": 4321, "tx_hash": REFUND_HASH})
    found = await withdraw_admin._find_existing_refund(wdm, _db(), "0x" + "aa" * 32)
    assert found == (REFUND_HASH, True)


@pytest.mark.asyncio
async def test_rejected_hash_is_dead_envelope_replaced(monkeypatch):
    """status=rejected → None: the dead envelope is replaced by a fresh
    refund, never adopted as 'refunded'."""
    from wallet_app.bridge import withdraw_admin

    wdm = _wdm_stub(
        monkeypatch,
        {"status": "rejected", "block_height": None, "tx_hash": REFUND_HASH, "rejection_reason": "bad sig"},
    )
    found = await withdraw_admin._find_existing_refund(wdm, _db(), "0x" + "aa" * 32)
    assert found is None


@pytest.mark.asyncio
async def test_pending_hash_refuses_the_retry(monkeypatch):
    """A live mempool view (state=pending) → raise: the tx may still seal,
    so a second refund must not be signed."""
    from wallet_app.bridge import withdraw_admin

    wdm = _wdm_stub(monkeypatch, {"state": "pending", "tx_hash": REFUND_HASH})
    with pytest.raises(RuntimeError, match="still pending"):
        await withdraw_admin._find_existing_refund(wdm, _db(), "0x" + "aa" * 32)


@pytest.mark.asyncio
async def test_unclassifiable_status_refuses(monkeypatch):
    """Any status that is neither confirmed+sealed nor rejected — failed,
    unknown, missing — refuses rather than guess."""
    from wallet_app.bridge import withdraw_admin

    for view in ({"status": "failed"}, {"status": "mempool-does-not-exist"}, {"tx_hash": REFUND_HASH}):
        wdm = _wdm_stub(monkeypatch, view)
        with pytest.raises(RuntimeError, match="unclassifiable"):
            await withdraw_admin._find_existing_refund(wdm, _db(), "0x" + "aa" * 32)


@pytest.mark.asyncio
async def test_absent_hash_still_proves_absent(monkeypatch):
    """404 → None as before: a recorded hash the chain no longer knows is a
    dead envelope and is replaced."""
    from wallet_app.bridge import withdraw_admin

    wdm = _wdm_stub(monkeypatch, None)
    found = await withdraw_admin._find_existing_refund(wdm, _db(), "0x" + "aa" * 32)
    assert found is None
