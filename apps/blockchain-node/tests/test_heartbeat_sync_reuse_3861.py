"""Pin test for MEM-HYGIENE-DEPS-1 (#3861) item 4.

``SubscriptionClient._heartbeat_loop`` used to construct a fresh ``ChainSync``
— and therefore a fresh ``httpx.AsyncClient`` — on every heartbeat interval,
never closing it. The loop must now build one ``ChainSync`` lazily and reuse
it across heartbeats, closing it when the loop exits.
"""

from __future__ import annotations

import asyncio
import time

import pytest

import aitbc_chain.subscription_client as sc_module
from aitbc_chain.subscription_client import SubscriptionClient

HUB = "http://hub-a:8202"
NODE = "node-1"
CHAIN = "bc-2"


class _FakeChainSync:
    """Stand-in for ChainSync: counts constructions, records get_sync_status calls."""

    instances: list[_FakeChainSync] = []

    def __init__(self, session_factory, chain_id: str = "") -> None:
        self.session_factory = session_factory
        self.chain_id = chain_id
        self.status_calls = 0
        self.closed = False
        _FakeChainSync.instances.append(self)

    def get_sync_status(self) -> dict:
        self.status_calls += 1
        return {"head_height": 42}

    async def close(self) -> None:
        self.closed = True


@pytest.fixture
def fake_sync(monkeypatch: pytest.MonkeyPatch) -> type[_FakeChainSync]:
    _FakeChainSync.instances = []
    monkeypatch.setattr(sc_module, "ChainSync", _FakeChainSync)
    # Shrink the sleep so several heartbeat iterations fit in the test window.
    monkeypatch.setattr(sc_module.settings, "heartbeat_interval", 0.01)
    return _FakeChainSync


@pytest.mark.asyncio
async def test_heartbeat_loop_reuses_single_chain_sync(fake_sync) -> None:
    client = SubscriptionClient(HUB, NODE, CHAIN)
    # Lease far from expiry so _heartbeat() (which would do real HTTP) never runs.
    client._lease_expiry = time.time() + 3600
    client._running = True

    task = asyncio.create_task(client._heartbeat_loop())
    await asyncio.sleep(0.12)
    client._running = False
    await asyncio.wait_for(task, timeout=5)

    assert len(fake_sync.instances) == 1
    sync = fake_sync.instances[0]
    assert sync.status_calls > 1  # several heartbeat iterations happened
    assert sync.closed is True  # AsyncClient released on loop exit


@pytest.mark.asyncio
async def test_heartbeat_loop_builds_no_sync_without_lease(fake_sync) -> None:
    client = SubscriptionClient(HUB, NODE, CHAIN)
    client._lease_expiry = 0.0  # no active lease -> height lookup skipped
    client._running = True

    task = asyncio.create_task(client._heartbeat_loop())
    await asyncio.sleep(0.05)
    client._running = False
    await asyncio.wait_for(task, timeout=5)

    assert fake_sync.instances == []
