"""Pins for MEM-P2P-MESH-DORMANT-1 (#3877): dormant TCP mesh latent bounds.

The p2p TCP mesh has no systemd unit and no enable flag — these tests pin
the latent bounds so the leaks cannot ship if the mesh is ever enabled:

1. ``_close_stream`` undoes handshake-time registrations
   (``hub_manager.unregister_peer`` + ``island_manager.remove_island_peer``)
   — ``HubManager.start()`` is never invoked, so disconnect is the only
   teardown.
2. ``seen_txs`` outbound path applies the same 200k bound as inbound.
3. ``_legacy_peers`` is not minted on inbound/outbound early returns.
4. ``_dial_peer`` discards the endpoint and closes the writer on handshake
   failure.
5. ``PeerInfo.last_seen`` uses the wall clock ``time.time()`` that
   ``HubManager`` cleanup compares against.
6. ``IslandManager.remove_island_peer`` prunes empty peer sets for islands
   the node is not a member of.
"""

from __future__ import annotations

import threading
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from aitbc_chain.network.island_manager import IslandManager
from aitbc_chain.p2p_network import P2PNetworkService


def _service() -> P2PNetworkService:
    return P2PNetworkService(host="127.0.0.1", port=7070, node_id="self", chain_id="c")


def _writer() -> MagicMock:
    writer = MagicMock()
    writer.close = MagicMock()
    writer.wait_closed = AsyncMock()
    return writer


# ---------------------------------------------------------------------------
# _close_stream teardown
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_close_stream_unregisters_hub_and_island_peer() -> None:
    svc = _service()
    svc.island_manager = MagicMock()
    svc.hub_manager = MagicMock()
    writer = _writer()
    svc.active_connections["peer-a"] = writer
    svc._peer_islands["peer-a"] = "island-9"

    await svc._close_stream(writer, "peer-a", ("10.0.0.1", 5000), ("10.0.0.1", 7071))

    svc.island_manager.remove_island_peer.assert_called_once_with("island-9", "peer-a")
    svc.hub_manager.unregister_peer.assert_called_once_with("peer-a")
    assert "peer-a" not in svc.active_connections
    assert "peer-a" not in svc._peer_islands
    writer.close.assert_called_once()


@pytest.mark.asyncio
async def test_close_stream_without_island_claim_skips_island_remove() -> None:
    svc = _service()
    svc.island_manager = MagicMock()
    svc.hub_manager = MagicMock()
    writer = _writer()
    svc.active_connections["peer-b"] = writer

    await svc._close_stream(writer, "peer-b", ("10.0.0.2", 5000), ("10.0.0.2", 7071))

    svc.island_manager.remove_island_peer.assert_not_called()
    svc.hub_manager.unregister_peer.assert_called_once_with("peer-b")


@pytest.mark.asyncio
async def test_inbound_registration_records_peer_island_for_teardown() -> None:
    """The island claim must be tracked at handshake so _close_stream can
    undo add_island_peer even though HubManager.start() never runs."""
    svc = _service()
    svc.island_manager = MagicMock()
    writer = _writer()
    peer = {
        "node_id": "peer-i",
        "listen_port": 7071,
        "island_id": "island-9",
        "is_hub": False,
        "chain_id": "c",
        "public_address": None,
        "public_port": None,
        "protocol_version": 2,
        "block_height": 0,
        "block_range": [0, 0],
    }
    monkeypatch_send = AsyncMock()
    svc._send_message = monkeypatch_send  # type: ignore[method-assign]
    # _listen_to_stream would block; stub it out — registration already ran.
    svc._listen_to_stream = AsyncMock()  # type: ignore[method-assign]
    await svc._register_inbound_peer(MagicMock(), writer, ("10.0.0.6", 5000), peer)
    assert svc._peer_islands["peer-i"] == "island-9"
    svc.island_manager.add_island_peer.assert_called_once_with("island-9", "peer-i")


@pytest.mark.asyncio
async def test_close_stream_tolerates_missing_managers() -> None:
    svc = _service()
    writer = _writer()
    svc.active_connections["peer-c"] = writer
    svc._peer_islands["peer-c"] = "island-1"

    await svc._close_stream(writer, "peer-c", ("10.0.0.3", 5000), ("10.0.0.3", 7071))
    assert "peer-c" not in svc._peer_islands


# ---------------------------------------------------------------------------
# seen_txs outbound bound
# ---------------------------------------------------------------------------


class _StubMempool:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._transactions = {"c": {"tx-1": SimpleNamespace(content={"tx": "data"})}}


def test_collect_unseen_mempool_txs_clears_at_cap() -> None:
    svc = _service()
    svc.seen_txs = {("c", f"old-{i}") for i in range(200_000)}
    txs = svc._collect_unseen_mempool_txs(_StubMempool())
    assert len(txs) == 1
    # The 200k stale entries were cleared; only the new tx remains marked.
    assert svc.seen_txs == {("c", "tx-1")}


def test_collect_unseen_mempool_txs_under_cap_marks_seen() -> None:
    svc = _service()
    svc.seen_txs = set()
    txs = svc._collect_unseen_mempool_txs(_StubMempool())
    assert len(txs) == 1
    assert ("c", "tx-1") in svc.seen_txs
    # Second pass: already seen, nothing new.
    assert svc._collect_unseen_mempool_txs(_StubMempool()) == []


# ---------------------------------------------------------------------------
# _legacy_peers early returns
# ---------------------------------------------------------------------------


def _handshake_reply(peer_id: str = "peer-x", **over) -> dict:
    msg = {
        "type": "handshake",
        "node_id": peer_id,
        "chain_id": "c",
        "island_id": "",
        "is_hub": False,
        "protocol_version": 1,  # legacy (< gossip_protocol_version=2)
        "block_height": 0,
        "block_range": [0, 0],
    }
    msg.update(over)
    return msg


@pytest.mark.asyncio
async def test_outbound_chain_mismatch_does_not_mint_legacy_peer() -> None:
    svc = _service()
    result = await svc._complete_outbound_handshake(_handshake_reply(chain_id="other-chain"), _writer(), ("10.0.0.9", 7070))
    assert result is None
    assert "peer-x" not in svc._legacy_peers
    assert "peer-x" not in svc.active_connections


@pytest.mark.asyncio
async def test_outbound_duplicate_does_not_mint_legacy_peer() -> None:
    svc = _service()
    svc.active_connections["peer-x"] = _writer()
    result = await svc._complete_outbound_handshake(_handshake_reply(), _writer(), ("10.0.0.9", 7070))
    assert result is None
    assert "peer-x" not in svc._legacy_peers


@pytest.mark.asyncio
async def test_outbound_accepted_peer_is_legacy_and_registered() -> None:
    svc = _service()
    writer = _writer()
    result = await svc._complete_outbound_handshake(_handshake_reply(), writer, ("10.0.0.9", 7070))
    assert result == "peer-x"
    assert "peer-x" in svc._legacy_peers
    assert svc.active_connections["peer-x"] is writer


@pytest.mark.asyncio
async def test_inbound_duplicate_does_not_mint_legacy_peer() -> None:
    svc = _service()
    svc.active_connections["peer-y"] = _writer()
    peer = {
        "node_id": "peer-y",
        "listen_port": 7071,
        "island_id": "",
        "is_hub": False,
        "chain_id": "c",
        "public_address": None,
        "public_port": None,
        "protocol_version": 1,
        "block_height": 0,
        "block_range": [0, 0],
    }
    writer = _writer()
    await svc._register_inbound_peer(MagicMock(), writer, ("10.0.0.8", 5000), peer)
    assert "peer-y" not in svc._legacy_peers
    writer.close.assert_called_once()


# ---------------------------------------------------------------------------
# _dial_peer failure cleanup
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_dial_peer_send_failure_discards_endpoint_and_closes_writer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    svc = _service()
    writer = _writer()
    reader = MagicMock()

    async def _fake_open(*args, **kwargs):
        return reader, writer

    monkeypatch.setattr("asyncio.open_connection", _fake_open)
    monkeypatch.setattr(svc, "_send_message", AsyncMock(side_effect=RuntimeError("dead socket")))

    await svc._dial_peer("10.1.2.3", 9999)

    assert ("10.1.2.3", 9999) not in svc.connected_endpoints
    writer.close.assert_called_once()
    writer.wait_closed.assert_awaited()


@pytest.mark.asyncio
async def test_dial_peer_refused_leaves_no_state(monkeypatch: pytest.MonkeyPatch) -> None:
    svc = _service()

    async def _refused(*args, **kwargs):
        raise ConnectionRefusedError("nope")

    monkeypatch.setattr("asyncio.open_connection", _refused)
    await svc._dial_peer("10.1.2.4", 9999)
    assert ("10.1.2.4", 9999) not in svc.connected_endpoints


# ---------------------------------------------------------------------------
# clock domain + island peer pruning
# ---------------------------------------------------------------------------


def test_register_outbound_peer_uses_wall_clock() -> None:
    svc = _service()
    captured: list = []
    svc.hub_manager = MagicMock()
    svc.hub_manager.register_peer.side_effect = lambda info: captured.append(info)

    svc._register_outbound_peer(
        "peer-z",
        {"public_address": None, "public_port": None, "listen_port": 7070},
        ("10.0.0.7", 7070),
        "island-7",
        False,
        "c",
        0,
        [0, 0],
    )
    assert captured, "hub_manager.register_peer was not called"
    peer_info = captured[0]
    # Must be wall-clock domain: HubManager._peer_cleanup compares
    # time.time() - last_seen > 300. A monotonic stamp (~small number)
    # would make every peer look stale instantly.
    assert abs(peer_info.last_seen - time.time()) < 60


def test_remove_island_peer_prunes_unknown_island_set() -> None:
    mgr = IslandManager("n", "default-island", "ait-test")
    mgr.add_island_peer("bogus-claimed-island", "peer-1")
    assert "bogus-claimed-island" in mgr.island_peers
    mgr.remove_island_peer("bogus-claimed-island", "peer-1")
    assert "bogus-claimed-island" not in mgr.island_peers


def test_remove_island_peer_keeps_member_island_set() -> None:
    mgr = IslandManager("n", "default-island", "ait-test")
    mgr.join_island("real-island", "real", "ait-real")
    mgr.add_island_peer("real-island", "peer-1")
    mgr.remove_island_peer("real-island", "peer-1")
    # Membership persists — only the peer is removed; the (empty) set stays.
    assert "real-island" in mgr.island_peers
    assert mgr.island_peers["real-island"] == set()
