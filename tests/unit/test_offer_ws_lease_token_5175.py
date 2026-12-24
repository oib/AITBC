"""#5175 pins: the offer subscription client must take over the lease token
the server sends in its WebSocket answer, and use the newest one on the
next reconnect.

Pre-fix the client reads tokens only from HTTP answers. The WS ack carries
the plaintext token in a frame with no ``event_type``, so ``_parse_message``
drops it before anyone looks at it — and the first frame is built once
before the reconnect loop, so even an adopted token would never be sent.
After a network break the server has revoked the old lease (last socket
closed) and issued a fresh one: every heartbeat with the token the client
still holds is refused, and the long-running ``trade watch`` dies at lease
expiry.

Pin matrix:
- defect: an ack frame carrying a fresh token is adopted
- defect: the reconnect's first frame carries the newest adopted token
  (the frame is built per-connect, not once before the loop)
- control: frames without a token leave the held one alone
- control: an explicit null token (renewal ack shape) does not clear it
- control: ordinary event frames still parse into OfferEvents
"""

from __future__ import annotations

import asyncio
import json
from unittest.mock import patch

from websockets.exceptions import ConnectionClosed

from aitbc.trading.subscription_client import OfferSubscriptionClient
from aitbc.trading.subscription_types import OfferSubscription


def _client() -> OfferSubscriptionClient:
    client = OfferSubscriptionClient(api_key="key-123", reconnect_delay_seconds=0.001)
    client._running = True
    client._subscriptions["ait-hub"] = OfferSubscription(chain_id="ait-hub")
    return client


def _ack_frame(token: str | None) -> str:
    """The server's subscribe ack — note: no event_type, exactly as shipped."""
    return json.dumps(
        {
            "status": "subscribed",
            "node_id": "node-1",
            "chain_id": "ait-hub",
            "filters": {},
            "lease_expiry": 9999999999.0,
            "lease_token": token,
        }
    )


class _FakeWS:
    """One connection: captures the first frame the client sends, replays
    the scripted inbound frames, then drops the connection."""

    def __init__(self, inbound: list[str], sent: list[str], on_exit=None):
        self._inbound = list(inbound)
        self._sent = sent
        self._on_exit = on_exit

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        if self._on_exit:
            self._on_exit()
        return False

    async def send(self, data):
        self._sent.append(data)

    def __aiter__(self):
        return self

    async def __anext__(self):
        if self._inbound:
            return self._inbound.pop(0)
        raise ConnectionClosed(None, None)


def _drive(client: OfferSubscriptionClient, scripts: list[list[str]]) -> list[list[str]]:
    """Run ``_ws_stream`` across len(scripts) connections; returns the
    first-frames captured per connection."""
    sent_per_conn: list[list[str]] = []
    state = {"conn": 0, "stopped": False}

    def _connect(url, **kwargs):
        idx = state["conn"]
        state["conn"] += 1
        sent: list[str] = []
        sent_per_conn.append(sent)
        inbound = scripts[idx] if idx < len(scripts) else []

        def stop():
            if idx >= len(scripts) - 1:
                client._running = False

        return _FakeWS(inbound, sent, on_exit=stop)

    async def run():
        with patch("websockets.connect", side_effect=_connect):
            async for _ in client._ws_stream("ait-hub", {}):
                pass

    asyncio.run(run())
    return sent_per_conn


class TestTokenAdoption:
    def test_ack_token_is_adopted(self):
        """Defect pin: the fresh plaintext token in the WS ack becomes the
        client's held lease token."""
        client = _client()
        _drive(client, [[_ack_frame("fresh-token-A")]])
        assert client._lease_token == "fresh-token-A", f"ack token dropped: client holds {client._lease_token!r}"

    def test_reconnect_first_frame_carries_newest_token(self):
        """Defect pin — the audit's exact shape: connection 1 issues token A,
        the drop revokes it server-side, connection 2 issues token B, and
        the NEXT reconnect must open with token B — not the stale frame
        built before the loop, and not token A."""
        client = _client()
        sent = _drive(
            client,
            [
                [_ack_frame("token-A")],
                [_ack_frame("token-B")],
                [],  # third connection: nothing inbound, closes at once
            ],
        )
        assert len(sent) >= 3, f"expected 3 connections, got {len(sent)}"
        third_first = json.loads(sent[2][0])
        assert third_first.get("lease_token") == "token-B", (
            f"reconnect opened with {third_first.get('lease_token')!r} — heartbeats die on the stale token"
        )


class TestAdoptionControls:
    def test_frames_without_token_leave_it_alone(self):
        """Control: a token already held survives frames that carry none."""
        client = _client()
        client._lease_token = "held-token"
        no_token_frame = json.dumps({"status": "subscribed", "chain_id": "ait-hub"})
        _drive(client, [[no_token_frame]])
        assert client._lease_token == "held-token"

    def test_null_token_does_not_clear(self):
        """Control: the renewal ack shape — lease_token explicitly null —
        must not wipe the token the client already holds."""
        client = _client()
        client._lease_token = "held-token"
        _drive(client, [[_ack_frame(None)]])
        assert client._lease_token == "held-token"

    def test_event_frames_still_parse(self):
        """Control: ordinary offer events keep flowing through the same
        message pump the adoption rides on."""
        client = _client()
        event_frame = json.dumps(
            {
                "event_type": "offer_created",
                "offer_id": "off-1",
                "chain_id": "ait-hub",
                "data": {},
            }
        )
        received: list = []

        async def run():
            with patch(
                "websockets.connect",
                side_effect=lambda *a, **k: _FakeWS([event_frame], [], on_exit=lambda: setattr(client, "_running", False)),
            ):
                async for event in client._ws_stream("ait-hub", {}):
                    received.append(event)

        asyncio.run(run())
        assert len(received) == 1, f"event frames no longer parse: {received}"
