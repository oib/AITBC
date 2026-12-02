"""MEM-WS-BOUNDS-1 (#3903): offer-WS client answers server pings with pongs.

The trading offer-subscription server bounds client silence at
``offer_ws_receive_timeout_seconds`` and refreshes liveness on every inbound
frame — it expects ``{"type": "pong"}`` per ``{"type": "ping"}``. The
websockets library's protocol-level ping/pong is invisible to the server's
``receive_text``, so the app-level reply must come from the client itself.
Without it every subscriber is closed ~60s after connect and reconnect-loops.
"""

from __future__ import annotations

import json
from typing import Any

import pytest

from aitbc.trading.subscription_client import OfferSubscriptionClient


def _client() -> OfferSubscriptionClient:
    return OfferSubscriptionClient(rpc_url="http://localhost:8104", node_id="n1")


class _FakeWebSocket:
    """Async-iterable websocket stub recording sent frames."""

    def __init__(self, messages: list[Any]):
        self._messages = messages
        self.sent: list[str] = []

    def __aiter__(self):
        async def _gen():
            for msg in self._messages:
                yield msg

        return _gen()

    async def send(self, data: str) -> None:
        self.sent.append(data)


async def _drain(client: OfferSubscriptionClient, ws: _FakeWebSocket) -> list[Any]:
    events = []
    async for event in client._iter_ws_messages(ws):
        events.append(event)
    return events


@pytest.mark.asyncio
async def test_ping_text_frame_gets_pong_reply() -> None:
    ws = _FakeWebSocket([json.dumps({"type": "ping", "timestamp": 1.0})])
    await _drain(_client(), ws)
    assert ws.sent == [json.dumps({"type": "pong"})]


@pytest.mark.asyncio
async def test_ping_bytes_frame_gets_pong_reply() -> None:
    ws = _FakeWebSocket([json.dumps({"type": "ping"}).encode()])
    await _drain(_client(), ws)
    assert ws.sent == [json.dumps({"type": "pong"})]


@pytest.mark.asyncio
async def test_ping_dict_frame_gets_pong_reply() -> None:
    ws = _FakeWebSocket([{"type": "ping", "timestamp": 2.0}])
    await _drain(_client(), ws)
    assert ws.sent == [json.dumps({"type": "pong"})]


@pytest.mark.asyncio
async def test_non_ping_frames_do_not_pong() -> None:
    ws = _FakeWebSocket(
        [
            json.dumps({"event_type": "created", "offer_id": "o1", "chain_id": "c1"}),
            "not json at all",
            json.dumps({"type": "something-else"}),
        ]
    )
    events = await _drain(_client(), ws)
    assert ws.sent == []
    # The offer event still parses through normally alongside the pong path.
    assert len(events) == 1
    assert events[0].offer_id == "o1"
