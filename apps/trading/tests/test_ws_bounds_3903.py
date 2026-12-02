"""MEM-WS-BOUNDS-1 (#3903): bounds on the trading offers WebSocket.

Pins the four defect classes from the card:

- ``receive_text`` is bounded by ``offer_ws_receive_timeout_seconds`` and
  oversized frames close the socket (1009);
- the heartbeat stops renewing the lease once the client is silent past the
  liveness window instead of renewing forever;
- a per-client-IP connection cap refuses sockets past
  ``offer_ws_max_connections_per_ip``;
- server->client sends are bounded (``_ws_send_json`` wait_for, flush
  callback timeout in OfferNotificationService).
"""

from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from starlette.websockets import WebSocketDisconnect

from trading_service.config import settings
from trading_service.routers import subscriptions as subs
from trading_service.routers.subscriptions import (
    _offer_ws_heartbeat,
    _ws_client_key,
    _ws_message_oversize,
    _ws_send_json,
)
from trading_service.services.offer_notification_service import OfferNotificationService


def _ws_stub(host: str = "testclient", headers: dict | None = None, peer: str = "testclient"):
    """Minimal WebSocket stand-in for the pure helpers."""
    return SimpleNamespace(
        client=SimpleNamespace(host=peer),
        headers=headers or {},
        host=host,
    )


class TestClientKey:
    def test_direct_peer_ip_used(self) -> None:
        ws = _ws_stub(peer="198.51.100.7")
        assert _ws_client_key(ws) == "198.51.100.7"

    def test_forwarded_for_honored_only_from_loopback(self) -> None:
        proxied = _ws_stub(peer="127.0.0.1", headers={"x-forwarded-for": "203.0.113.9, 10.0.0.1"})
        assert _ws_client_key(proxied) == "203.0.113.9"
        # A direct (non-loopback) peer must not be able to spoof its key.
        spoofed = _ws_stub(peer="198.51.100.7", headers={"x-forwarded-for": "203.0.113.9"})
        assert _ws_client_key(spoofed) == "198.51.100.7"

    def test_real_ip_fallback_and_unknown(self) -> None:
        ws = _ws_stub(peer="::1", headers={"x-real-ip": "203.0.113.10"})
        assert _ws_client_key(ws) == "203.0.113.10"
        assert _ws_client_key(_ws_stub(peer="")) == "unknown"


class TestMessageBounds:
    def test_oversize_helper(self, monkeypatch) -> None:
        monkeypatch.setattr(settings, "offer_ws_max_message_bytes", 8)
        assert _ws_message_oversize("x" * 9)
        assert not _ws_message_oversize("x" * 8)

    def test_oversize_config_frame_closes_socket(self, client, monkeypatch) -> None:
        monkeypatch.setattr(settings, "offer_ws_max_message_bytes", 8)
        with client.websocket_connect("/v1/trading/offers/subscribe/ws") as ws:
            ws.send_text("x" * 64)
            assert ws.receive_json() == {"error": "message too large"}
            with pytest.raises(WebSocketDisconnect):
                ws.receive_json()


class TestPerIpCap:
    def test_second_socket_refused_over_cap(self, client, monkeypatch) -> None:
        monkeypatch.setattr(settings, "offer_ws_max_connections_per_ip", 1)
        node = "ws-cap-node-3903"
        subs._ws_connections_by_ip.pop("testclient", None)
        with client.websocket_connect("/v1/trading/offers/subscribe/ws") as ws1:
            ws1.send_json({"node_id": node, "chain_id": "ait-hub"})
            assert ws1.receive_json()["status"] == "subscribed"
            with client.websocket_connect("/v1/trading/offers/subscribe/ws") as ws2:
                ws2.send_json({"node_id": node, "chain_id": "ait-hub"})
                assert ws2.receive_json() == {"error": "too many connections"}
                with pytest.raises(WebSocketDisconnect):
                    ws2.receive_json()
        assert "testclient" not in subs._ws_connections_by_ip


class TestReceiveTimeout:
    def test_silent_client_socket_closes(self, client, monkeypatch) -> None:
        monkeypatch.setattr(settings, "offer_ws_receive_timeout_seconds", 0.3)
        monkeypatch.setattr(settings, "offer_subscription_heartbeat_seconds", 60)
        node = "ws-silent-node-3903"
        subs._ws_connections_by_node.pop(node, None)
        with client.websocket_connect("/v1/trading/offers/subscribe/ws") as ws:
            ws.send_json({"node_id": node, "chain_id": "ait-hub"})
            assert ws.receive_json()["status"] == "subscribed"
            # No further frames: the receive task must time out and the
            # endpoint's finally must release the lease/feed slot.
            with pytest.raises(WebSocketDisconnect):
                ws.receive_json()
        assert subs._ws_connections_by_node.get(node) is None


class TestHeartbeatLiveness:
    async def test_silent_client_stops_lease_renewal(self, monkeypatch) -> None:
        monkeypatch.setattr(settings, "offer_subscription_heartbeat_seconds", 0.01)
        monkeypatch.setattr(settings, "offer_ws_receive_timeout_seconds", 60)
        sub_svc = SimpleNamespace(renew_lease=AsyncMock())
        websocket = SimpleNamespace(
            close=AsyncMock(),
            send_json=AsyncMock(),
        )
        conn = {"last_rx": time.time() - 120}  # silent well past the window
        await _offer_ws_heartbeat(websocket, sub_svc, "n", "sub", conn)
        sub_svc.renew_lease.assert_not_awaited()
        websocket.close.assert_awaited()

    async def test_live_client_still_renews(self, monkeypatch) -> None:
        monkeypatch.setattr(settings, "offer_subscription_heartbeat_seconds", 0.01)
        monkeypatch.setattr(settings, "offer_ws_receive_timeout_seconds", 60)
        sub_svc = SimpleNamespace(renew_lease=AsyncMock())
        websocket = SimpleNamespace(close=AsyncMock(), send_json=AsyncMock())
        conn = {"last_rx": time.time()}
        task = asyncio.create_task(_offer_ws_heartbeat(websocket, sub_svc, "n", "sub", conn))
        await asyncio.sleep(0.05)
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        sub_svc.renew_lease.assert_awaited()


class TestSendBound:
    async def test_ws_send_json_times_out(self, monkeypatch) -> None:
        monkeypatch.setattr(settings, "offer_ws_send_timeout_seconds", 0.05)

        async def _hang(_payload):
            await asyncio.sleep(10)

        websocket = SimpleNamespace(send_json=_hang)
        with pytest.raises(TimeoutError):
            await _ws_send_json(websocket, {"type": "ping"})

    async def test_flush_callback_timeout(self, monkeypatch) -> None:
        import trading_service.services.offer_notification_service as ons

        monkeypatch.setattr(ons, "_CALLBACK_TIMEOUT_SECONDS", 0.05)
        svc = OfferNotificationService(debounce_ms=1)
        sub_id = "sub-3903"

        async def _hang(_notification):
            await asyncio.sleep(10)

        sub = SimpleNamespace(to_filters_dict=lambda: {})
        await svc.register_subscriber(sub_id, sub, _hang)
        svc._pending[sub_id] = [SimpleNamespace(chain_id="c")]  # noqa: SLF001
        monkeypatch.setattr(
            ons.OfferNotification, "build", staticmethod(lambda events, chain_id="": SimpleNamespace(batch_size=len(events)))
        )
        start = time.monotonic()
        await svc._flush_batch(sub_id)  # noqa: SLF001
        assert time.monotonic() - start < 5


class TestUvicornWsMaxSize:
    def test_trading_main_caps_ws_message_size(self, monkeypatch) -> None:
        import uvicorn

        import trading_service.main as trading_main

        calls = []
        monkeypatch.setattr(uvicorn, "run", lambda *a, **kw: calls.append((a, kw)))
        trading_main.main()
        assert calls and calls[0][1]["ws_max_size"] == 1024 * 1024
