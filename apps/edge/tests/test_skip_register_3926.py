"""EDGE-UNREGISTER-1/#3926: EDGE_SKIP_REGISTER opts a decommissioned edge
out of the startup re-register upsert.

``POST /rpc/edge/deregister`` flips ``status`` to ``"deactivated"``, but the
edge service re-registers on every boot and the upsert resets ``active`` —
without this flag a deregistered node silently re-announces itself on the
next restart. The flag is the documented pair for deregister + stopped unit.
"""

from __future__ import annotations

from typing import Any

import pytest

from aitbc_edge import main as edge_main


class _StubRPC:
    """BlockchainRPCClient double that records whether register_edge ran."""

    calls: list[dict[str, Any]] = []

    def __init__(self, *a, **kw):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def register_edge(self, payload, timeout=10.0):
        type(self).calls.append(payload)
        return {}


@pytest.fixture
def _stub_rpc(monkeypatch):
    _StubRPC.calls = []
    monkeypatch.setattr(edge_main, "BlockchainRPCClient", _StubRPC)
    return _StubRPC


@pytest.mark.asyncio
@pytest.mark.parametrize("value", ["1", "true", "TRUE", "yes", "on"])
async def test_skip_register_env_skips_startup_registration(monkeypatch, _stub_rpc, value):
    monkeypatch.setenv("EDGE_SKIP_REGISTER", value)
    await edge_main._register_edge_node_on_blockchain()
    assert _stub_rpc.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("value", ["", "0", "false", "no"])
async def test_skip_register_unset_or_falsy_still_registers(monkeypatch, _stub_rpc, value):
    monkeypatch.setenv("EDGE_SKIP_REGISTER", value)
    await edge_main._register_edge_node_on_blockchain()
    assert len(_stub_rpc.calls) == 1
    assert _stub_rpc.calls[0]["node_id"]
