"""#4526: CLOSE_WAIT fd leak pins — websocket gossip connection lifecycle.

Defect shape: a dialed websocket whose owning task is cancelled mid-handshake
(authentication / peer-auth send) escapes the cleanup path because
``except Exception`` does not catch ``asyncio.CancelledError`` — the connected
socket is never closed nor registered, no reader ever starts, and when the
server eventually closes it the client fd rots in CLOSE_WAIT forever.
"""

from __future__ import annotations

import asyncio
import json
import sys
import time
from typing import Any

import pytest

sys.path.insert(0, "apps/blockchain-node/src") if "apps/blockchain-node/src" not in sys.path else None

from aitbc_chain.config import settings  # noqa: E402
from aitbc_chain.gossip.backends.websocket import WebsocketGossipBackend  # noqa: E402

pytestmark = pytest.mark.asyncio


async def test_cancelled_dial_during_auth_closes_socket(monkeypatch: pytest.MonkeyPatch) -> None:
    """Cancel the dial task mid-auth: the freshly connected websocket must be
    closed (server observes the disconnect), not orphaned."""
    import websockets

    server_disconnect = asyncio.Event()
    challenge_sent = asyncio.Event()

    async def handler(ws: Any) -> None:
        try:
            await ws.send(json.dumps({"type": "auth_challenge", "challenge": "ab" * 16, "timestamp": time.time()}))
            challenge_sent.set()
            # never answer the auth response — client blocks in the auth_ok
            # wait. recv() (not sleep) so the protocol-level close teardown
            # surfaces here promptly when the client closes its transport.
            while True:
                await ws.recv()
        except websockets.ConnectionClosed:
            return
        finally:
            server_disconnect.set()

    monkeypatch.setattr(settings, "proposer_id", "0x" + "aa" * 20)
    monkeypatch.setattr(settings, "proposer_key", "22" * 32)
    monkeypatch.setattr(settings, "gossip_auth_timeout", 10.0)
    # auth is a one-shot signature; patch out the crypto so the test does not
    # depend on key plumbing — the lifecycle under test is downstream of it.
    monkeypatch.setattr("aitbc_chain.gossip.backends.websocket.sign_consensus_message", lambda m, k: "sig")
    monkeypatch.setattr("aitbc_chain.gossip.backends.websocket.build_auth_message", lambda *a, **k: "msg")

    server = await websockets.serve(handler, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]

    backend = WebsocketGossipBackend(f"ws://127.0.0.1:{port}/rpc/gossip/ws", chain_id="bc-test")
    backend._api_key = None
    await backend.start()

    task = asyncio.ensure_future(backend.subscribe("blocks.bc-test"))
    # wait until the client is definitely inside the auth_ok wait
    await asyncio.wait_for(challenge_sent.wait(), timeout=5.0)
    await asyncio.sleep(0.4)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    # The orphan window: ws is connected, auth never completes. With the fix
    # the dial cleanup closes it promptly; the server must observe the close.
    try:
        await asyncio.wait_for(server_disconnect.wait(), timeout=4.0)
        orphaned = False
    except asyncio.TimeoutError:
        orphaned = True

    server.close()
    await server.wait_closed()
    assert not orphaned, "cancelled mid-auth dial orphaned its websocket — server never saw a close (CLOSE_WAIT seed)"
