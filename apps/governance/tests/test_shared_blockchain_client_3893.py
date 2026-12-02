"""MEM-GOV-CLIENT-LEAK-1 (#3893): one shared BlockchainClient per app.

``get_governance_service`` used to build a fresh ``BlockchainClient`` — and
lazily, a fresh ``httpx.AsyncClient`` — on every chain-touching request, and
nothing ever called ``aclose()``: fd/socket churn plus an unbounded client
count under load. The client now lives on ``app.state`` for the process
lifetime: created by the lifespan, closed in its ``finally``, shared by the
dependency (with a locked lazy fallback for the no-lifespan path).
"""

import asyncio
from types import SimpleNamespace

import httpx
import pytest

from governance_service import main
from governance_service.clients.blockchain import BlockchainClient


def _fake_request():
    return SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace()))


@pytest.mark.asyncio
async def test_dependency_shares_one_blockchain_client_across_requests():
    """Two dependency resolutions hand out services over the SAME client."""
    request = _fake_request()
    svc1 = await main.get_governance_service(request, session=None)
    svc2 = await main.get_governance_service(request, session=None)
    assert svc1._blockchain is svc2._blockchain
    assert request.app.state.blockchain_client is svc1._blockchain
    assert isinstance(svc1._blockchain, BlockchainClient)


@pytest.mark.asyncio
async def test_concurrent_first_requests_build_exactly_one_client():
    """The lazy fallback lock keeps racing first-requests from doubling up."""
    request = _fake_request()
    svc1, svc2 = await asyncio.gather(
        main.get_governance_service(request, session=None),
        main.get_governance_service(request, session=None),
    )
    assert svc1._blockchain is svc2._blockchain


@pytest.mark.asyncio
async def test_lifespan_creates_and_closes_the_shared_client():
    """Lifespan parks the client on app.state and aclose()s it on shutdown."""
    client = None
    async with main.lifespan(main.app):
        client = main.app.state.blockchain_client
        assert isinstance(client, BlockchainClient)
        # Force the lazy httpx.AsyncClient into existence so aclose has
        # something real to close — no request is made.
        client._client = httpx.AsyncClient()
        assert not client._client.is_closed
    assert client is not None
    assert client._client is None or client._client.is_closed
