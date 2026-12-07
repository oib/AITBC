"""#4425 pins: shared mempool client sender-scoping + full-window semantics.

AUDIT-SWE-MEMPOOL-PROBE-ROOT-PATH-404-1 secondary items: the market
``BlockchainRPCClient.get_mempool`` must pass ``sender=`` through to
``/rpc/mempool`` and must never translate a non-dict 200 body into an
empty pool (which downstream reads as proven-absent). Pool-hub's two
probes inherit both fixes plus the full-window = "cannot tell" rule.
"""

from __future__ import annotations

from datetime import UTC, datetime
from unittest.mock import AsyncMock

import pytest
from aitbc.market.blockchain_rpc import BlockchainRPCClient
from poolhub.clients.blockchain import PoolHubBlockchainClient
from poolhub.models import RewardPayout

SIGNER_ADDRESS = "0x1a642f0E3c3aF545E7AcBD38b07251B3990914F1"
SIGNER_KEY = "0101010101010101010101010101010101010101010101010101010101010101"
_MEMPOOL_PROBE_LIMIT = 500


@pytest.fixture
def client():
    return PoolHubBlockchainClient(signer_address=SIGNER_ADDRESS, signer_private_key=SIGNER_KEY)


def _payout_row(**kw) -> RewardPayout:
    defaults = {
        "miner_id": "miner-1",
        "chain_id": "ait-hub",
        "epoch_number": 0,
        "amount": 5000,
        "status": "failed",
        "created_at": datetime.now(UTC),
        "reconcile_attempts": 0,
    }
    defaults.update(kw)
    return RewardPayout(**defaults)


# --- BlockchainRPCClient.get_mempool ---------------------------------------------


class _FakeResp:
    def __init__(self, data):
        self._data = data

    def raise_for_status(self) -> None:
        return None

    def json(self):
        return self._data


class _FakeHttpClient:
    def __init__(self, data):
        self._data = data
        self.requests: list[tuple[str, dict]] = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def get(self, url, params=None):
        self.requests.append((url, params or {}))
        return _FakeResp(self._data)


@pytest.mark.asyncio
async def test_get_mempool_passes_sender_and_path(monkeypatch) -> None:
    fake = _FakeHttpClient({"success": True, "transactions": [], "count": 0})
    monkeypatch.setattr(BlockchainRPCClient, "_client", lambda self: fake)
    rpc = BlockchainRPCClient(rpc_url="http://node.test")
    await rpc.get_mempool(chain_id="bc-2", limit=100, sender=SIGNER_ADDRESS)
    url, params = fake.requests[-1]
    assert url == "http://node.test/rpc/mempool"
    assert params["sender"] == SIGNER_ADDRESS
    assert params["chain_id"] == "bc-2"


@pytest.mark.asyncio
async def test_get_mempool_non_dict_body_raises_not_empty(monkeypatch) -> None:
    """A 200 with a list/string body is malformed — it must raise so the
    caller's probe-failure path engages, never read as proven-absent."""
    fake = _FakeHttpClient(["not", "a", "dict"])
    monkeypatch.setattr(BlockchainRPCClient, "_client", lambda self: fake)
    rpc = BlockchainRPCClient(rpc_url="http://node.test")
    with pytest.raises(ValueError, match="non-dict"):
        await rpc.get_mempool(chain_id="bc-2")


# --- pool-hub probes ---------------------------------------------------------------


@pytest.mark.asyncio
async def test_occupied_nonces_scopes_sender_and_reads_window(client) -> None:
    get_mempool = AsyncMock(return_value={"transactions": [{"from": SIGNER_ADDRESS, "nonce": 3}]})
    client._rpc.get_mempool = get_mempool
    occupied = await client._mempool_occupied_nonces(SIGNER_ADDRESS)
    assert occupied == frozenset({3})
    _, kwargs = get_mempool.call_args
    assert kwargs["sender"] == SIGNER_ADDRESS


@pytest.mark.asyncio
async def test_occupied_nonces_full_window_is_probe_failure(client) -> None:
    """len(transactions) >= limit → None (degrade), never an under-counted
    occupancy set that would sign into an occupied slot."""
    get_mempool = AsyncMock(
        return_value={"transactions": [{"from": SIGNER_ADDRESS, "nonce": n} for n in range(_MEMPOOL_PROBE_LIMIT)]}
    )
    client._rpc.get_mempool = get_mempool
    assert await client._mempool_occupied_nonces(SIGNER_ADDRESS) is None


@pytest.mark.asyncio
async def test_occupied_nonces_non_list_transactions_is_probe_failure(client) -> None:
    client._rpc.get_mempool = AsyncMock(return_value={"transactions": {"bad": "shape"}})
    assert await client._mempool_occupied_nonces(SIGNER_ADDRESS) is None


@pytest.mark.asyncio
async def test_find_pending_reward_tx_scopes_signer_and_full_window_unknown(client) -> None:
    get_mempool = AsyncMock(return_value={"transactions": []})
    client._rpc.get_mempool = get_mempool
    row = _payout_row()
    assert await client._find_pending_reward_tx(row, "job-1") is False
    _, kwargs = get_mempool.call_args
    assert kwargs["sender"] == SIGNER_ADDRESS

    get_mempool.return_value = {"transactions": [{"from": SIGNER_ADDRESS}] * _MEMPOOL_PROBE_LIMIT}
    assert await client._find_pending_reward_tx(row, "job-1") is None
