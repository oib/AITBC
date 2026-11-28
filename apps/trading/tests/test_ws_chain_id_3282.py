"""Pins for #3282 (AUDIT-TRADING-WS-CHAIN-ID-UNVALIDATED).

The offer WebSocket accepted any first-frame ``chain_id`` and called
``start_chain`` for it: every distinct value spawned an ``offer-sub-*`` +
``offer-reconnect-*`` task pair and a dedicated gossip Redis connection
that survived the socket forever. Now the handshake validates the id
(``^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$``, str only), caps concurrently
subscribed chains, and the last socket off a chain stops its feed.
"""

from __future__ import annotations

import time
import uuid

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

WS_PATH = "/v1/trading/offers/subscribe/ws"


def _client() -> TestClient:
    from trading_service.main import app

    return TestClient(app, headers={"X-Trading-Api-Key": "test-trading-key"})


def _node_id() -> str:
    return f"t3282-{uuid.uuid4().hex[:8]}"


def _open_ws(client: TestClient, node_id: str, chain_id, lease_token: str | None = None):
    ws = client.websocket_connect(WS_PATH)
    ws.__enter__()
    frame: dict = {"node_id": node_id, "chain_id": chain_id}
    if lease_token is not None:
        frame["lease_token"] = lease_token
    ws.send_json(frame)
    return ws


def _expect_policy_close(ws) -> None:
    """Server sends an error frame then closes with 1008."""
    msg = ws.receive_json()
    assert "error" in msg
    with pytest.raises(WebSocketDisconnect):
        ws.receive_json()
    ws.__exit__(None, None, None)


class TestChainIdValidation:
    def test_non_string_chain_id_gets_clean_1008(self) -> None:
        client = _client()
        ws = _open_ws(client, _node_id(), ["not", "a", "string"])
        _expect_policy_close(ws)

    def test_junk_chain_id_gets_clean_1008(self) -> None:
        client = _client()
        ws = _open_ws(client, _node_id(), "x" * 200)
        _expect_policy_close(ws)

    def test_invalid_charset_chain_id_gets_clean_1008(self) -> None:
        client = _client()
        ws = _open_ws(client, _node_id(), "bad chain; DROP")
        _expect_policy_close(ws)

    def test_rejected_chain_spawns_no_feed(self) -> None:
        from trading_service.state import get_subscription_service

        svc = get_subscription_service()
        before = set(svc._subscription_tasks)  # noqa: SLF001
        client = _client()
        ws = _open_ws(client, _node_id(), "junk" * 60)
        _expect_policy_close(ws)
        assert set(svc._subscription_tasks) == before  # noqa: SLF001


class TestChainFeedLifecycle:
    def test_socket_close_stops_chain_feed(self) -> None:
        from trading_service.state import get_subscription_service

        svc = get_subscription_service()
        chain = f"pin3282-{uuid.uuid4().hex[:8]}"
        client = _client()
        ws = _open_ws(client, _node_id(), chain)
        ack = ws.receive_json()
        assert ack["status"] == "subscribed"
        assert svc.is_chain_subscribed(chain)
        ws.__exit__(None, None, None)

        # The endpoint finally runs asynchronously after the socket closes.
        for _ in range(100):
            if not svc.is_chain_subscribed(chain):
                break
            time.sleep(0.05)
        assert not svc.is_chain_subscribed(chain)

    def test_sibling_socket_keeps_feed_alive(self) -> None:
        from trading_service.state import get_subscription_service

        svc = get_subscription_service()
        chain = f"pin3282s-{uuid.uuid4().hex[:8]}"
        client = _client()
        node = _node_id()
        ws1 = _open_ws(client, node, chain)
        ack1 = ws1.receive_json()
        assert ack1["status"] == "subscribed"
        ws2 = _open_ws(client, node, chain, lease_token=ack1["lease_token"])
        ack2 = ws2.receive_json()
        assert ack2["status"] == "subscribed"

        ws1.__exit__(None, None, None)
        time.sleep(0.3)
        assert svc.is_chain_subscribed(chain)  # sibling still holds it

        ws2.__exit__(None, None, None)
        for _ in range(100):
            if not svc.is_chain_subscribed(chain):
                break
            time.sleep(0.05)
        assert not svc.is_chain_subscribed(chain)

    def test_fresh_chain_ids_leave_no_tasks(self) -> None:
        """The audit's pin: N sockets with fresh chain ids leave nothing."""
        from trading_service.state import get_subscription_service

        svc = get_subscription_service()
        client = _client()
        chains = [f"pin3282m-{uuid.uuid4().hex[:8]}" for _ in range(5)]
        sockets = []
        for chain in chains:
            ws = _open_ws(client, _node_id(), chain)
            assert ws.receive_json()["status"] == "subscribed"
            sockets.append(ws)
        for ws in sockets:
            ws.__exit__(None, None, None)

        for _ in range(200):
            if all(not svc.is_chain_subscribed(c) for c in chains):
                break
            time.sleep(0.05)
        for chain in chains:
            assert not svc.is_chain_subscribed(chain)


class TestSubscribedChainCap:
    def test_new_chain_rejected_at_cap(self, monkeypatch) -> None:
        from trading_service.routers import subscriptions as subs
        from trading_service.state import get_subscription_service

        svc = get_subscription_service()
        monkeypatch.setattr(subs, "_MAX_SUBSCRIBED_CHAINS", svc.subscribed_chain_count)
        client = _client()
        ws = _open_ws(client, _node_id(), f"cap3282-{uuid.uuid4().hex[:8]}")
        _expect_policy_close(ws)
