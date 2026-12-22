"""#5084 pins — highest pending + 1 signs above a nonce hole and stalls behind it.

The escrow settlement signer floored its next nonce at
``max(sealed, highest_pending + 1)``. When the pending set has a hole —
e.g. sealed=5, pending nonces {5,6,8} because 7 was never signed or its
entry died — the signer picks 9. Apply seals nonces sequentially: 9 can
never land until 7 does, nothing will ever produce 7, and every later
signature stacks up behind the hole forever. The correct next nonce is
the lowest slot at or above ``sealed`` no pending entry occupies — the
hole itself is the only slot that can land.

The CLI's ``pending_nonce_floor`` has filled the lowest gap since #2745
and the coordinator's agent-wallet signer since #4436 — the node's own
escrow signer (and the coordinator's grant treasury read) never got the
same fix.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

import aitbc_chain.rpc.escrow_routes as escrow_routes

SENDER = "0x" + "ab" * 20


@pytest.fixture(autouse=True)
def _rpc_url(monkeypatch):
    monkeypatch.setattr(escrow_routes, "_HUB_RPC_URL", "http://hub.test:8202/rpc")


def _resp(body: dict, status: int = 200) -> MagicMock:
    r = MagicMock()
    r.status_code = status
    r.json = MagicMock(return_value=body)
    return r


def _mempool(transactions: list) -> dict:
    return {"transactions": transactions, "count": len(transactions), "chain_id": "test"}


def _pending(nonce: int, sender: str = SENDER) -> dict:
    return {"tx_hash": "0x" + "1" * 64, "type": "ESCROW_RELEASE", "from": sender, "nonce": nonce, "payload": {}}


def _patch_get(monkeypatch, body: dict, status: int = 200):
    spy = AsyncMock(return_value=_resp(body, status))
    monkeypatch.setattr(escrow_routes.SharedHttpClient, "get", spy)
    return spy


@pytest.mark.asyncio
async def test_nonce_fills_the_hole_instead_of_signing_above_it(monkeypatch):
    """Attack pin: sealed=5, pending {5,6,8} — the hole at 7 is the only
    slot that can ever land. Signing 9 stalls behind it forever."""
    _patch_get(monkeypatch, _mempool([_pending(5), _pending(6), _pending(8)]))
    floor = await escrow_routes._mempool_nonce_floor(SENDER, 5)
    assert floor == 7, f"signed above the hole at {floor} — that nonce can never seal until 7 does"


@pytest.mark.asyncio
async def test_contiguous_pending_still_signs_above_the_highest(monkeypatch):
    """Control: sealed=5, pending {5,6,7} — no hole, next is 8 as before."""
    _patch_get(monkeypatch, _mempool([_pending(5), _pending(6), _pending(7)]))
    floor = await escrow_routes._mempool_nonce_floor(SENDER, 5)
    assert floor == 8


@pytest.mark.asyncio
async def test_empty_pending_signs_at_sealed(monkeypatch):
    """Control: nothing pending — the sealed nonce itself is free."""
    _patch_get(monkeypatch, _mempool([]))
    floor = await escrow_routes._mempool_nonce_floor(SENDER, 5)
    assert floor == 5


@pytest.mark.asyncio
async def test_other_senders_entries_do_not_fill_the_view(monkeypatch):
    """Control: entries from other senders must not occupy this sender's slots."""
    other = "0x" + "ef" * 20
    _patch_get(monkeypatch, _mempool([_pending(5, sender=other), _pending(6, sender=other)]))
    floor = await escrow_routes._mempool_nonce_floor(SENDER, 5)
    assert floor == 5


@pytest.mark.asyncio
async def test_hole_below_sealed_is_not_reused(monkeypatch):
    """Attack-pin companion: sealed=8 with pending {8} — 5,6,7 are below the
    sealed nonce so they are NOT holes this signer can use; next is 9."""
    _patch_get(monkeypatch, _mempool([_pending(8)]))
    floor = await escrow_routes._mempool_nonce_floor(SENDER, 8)
    assert floor == 9
