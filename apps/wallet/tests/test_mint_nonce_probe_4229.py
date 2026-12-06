"""#4229 AUDIT-WAD-MINT-NONCE-PROBE-WRONG-ROUTE-1 pins.

``_pending_mint_nonce`` probed ``{BLOCKCHAIN_RPC_URL}/mempool`` — a path the
node does not serve (the RPC router mounts under ``/rpc``). Every probe
404'd into an empty ``transactions`` list with no warning, so back-to-back
deposit mints re-signed the same nonce slot and #3314's floor was inert.
The probe now hits ``/rpc/mempool?nonce_view=true`` and treats a non-2xx
like any other probe miss: logged, degrade to the sealed nonce.
"""

from __future__ import annotations

import httpx
import pytest


class _RouteTableClient:
    """Fake node serving only the real route table: ``/rpc/mempool`` is
    routed, bare ``/mempool`` 404s — exactly like the node (#4229)."""

    mempool: dict = {"transactions": []}
    status: int = 200

    @staticmethod
    async def get(url, **kwargs):
        path = httpx.URL(url).path
        request = httpx.Request("GET", url)
        if path == "/rpc/mempool":
            return httpx.Response(_RouteTableClient.status, json=_RouteTableClient.mempool, request=request)
        return httpx.Response(404, json={"detail": "Not Found"}, request=request)


@pytest.fixture(autouse=True)
def _reset_routes():
    _RouteTableClient.mempool = {"transactions": []}
    _RouteTableClient.status = 200


@pytest.fixture
def bm(monkeypatch):
    from wallet_app.bridge import bridge_monitor as _bm

    monkeypatch.setattr(_bm, "SharedHttpClient", _RouteTableClient)
    monkeypatch.setenv("CHAIN_ID", "test-chain")
    return _bm


@pytest.mark.asyncio
async def test_probe_reads_real_mempool_route(bm):
    """Pending occupants on the real route bump the floor past the sealed
    nonce — pre-fix the bare ``/mempool`` 404 read as 'nothing pending'."""
    sender = "0x" + "b" * 40
    _RouteTableClient.mempool = {
        "transactions": [
            {"from": sender, "nonce": 5},
            {"from": "0x" + "e" * 40, "nonce": 5},  # other sender — ignored
            {"from": sender, "nonce": 7},
        ]
    }

    nonce = await bm._pending_mint_nonce(5, sender)

    assert nonce == 6


@pytest.mark.asyncio
async def test_non_2xx_probe_degrades_to_sealed_nonce(bm):
    """A 5xx on the real route is a probe miss like any transport failure —
    logged warning, sealed nonce, never an exception."""
    _RouteTableClient.status = 500

    nonce = await bm._pending_mint_nonce(9, "0x" + "b" * 40)

    assert nonce == 9


@pytest.mark.asyncio
async def test_incomplete_nonce_view_degrades_to_sealed_nonce(bm):
    """``nonce_view_complete: false`` is the node's 'cannot classify' — the
    probe must not sign past occupants it could not see."""
    _RouteTableClient.mempool = {"success": False, "nonce_view_complete": False, "transactions": []}

    nonce = await bm._pending_mint_nonce(9, "0x" + "b" * 40)

    assert nonce == 9


@pytest.mark.asyncio
async def test_legacy_unmarked_listing_still_counts(bm):
    """A node predating ``nonce_view`` answers the ordinary unmarked listing;
    its occupants still count (conservative floor)."""
    sender = "0x" + "b" * 40
    _RouteTableClient.mempool = {"transactions": [{"from": sender, "nonce": 5}]}

    nonce = await bm._pending_mint_nonce(5, sender)

    assert nonce == 6
