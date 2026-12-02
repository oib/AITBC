"""Integration tests for v0.8.2 offer subscription features (B8).

Tests cover:
- OfferSubscriptionService: event handling, cache updates, status tracking
- OfferNotificationService: saved query matching, debounced batches
- OfferSearchService: in-memory fallback search
- CLI commands: smoke tests for watch, subscription-status, search
- WebSocket endpoint: subscription registration and event streaming
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime

import pytest

from aitbc.trading.offer_cache import OfferCache
from aitbc.trading.offer_types import SyncedOffer
from aitbc.trading.subscription_types import (
    OfferEvent,
    OfferNotification,
    OfferSubscription,
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_offer(
    offer_id: str = "offer-1", chain_id: str = "ait-hub", price: float = 5.0, status: str = "available"
) -> SyncedOffer:
    return SyncedOffer(
        offer_id=offer_id,
        chain_id=chain_id,
        provider="provider-1",
        service_type="gpu_market",
        price=price,
        quantity=1,
        status=status,
        attributes={"region": "us-east", "gpu_model": "A100"},
        last_synced=datetime.now(UTC).isoformat(),
        sync_status="fresh",
        sync_confidence=1.0,
    )


def _make_event(
    event_type: str = "created",
    offer_id: str = "offer-1",
    chain_id: str = "ait-hub",
    offer: SyncedOffer | None = None,
) -> OfferEvent:
    return OfferEvent(
        event_type=event_type,
        offer_id=offer_id,
        chain_id=chain_id,
        offer=offer,
        timestamp=datetime.now(UTC).isoformat(),
        source="test",
    )


# ---------------------------------------------------------------------------
# OfferSubscriptionService tests
# ---------------------------------------------------------------------------


class TestOfferSubscriptionService:
    @pytest.mark.asyncio
    async def test_start_and_stop_chain(self) -> None:
        from trading_service.services.offer_subscription_service import OfferSubscriptionService

        svc = OfferSubscriptionService()
        await svc.start_chain("ait-hub")
        assert svc.running
        assert svc.get_chain_status()[0]["chain_id"] == "ait-hub"
        assert svc.get_chain_status()[0]["status"] == "subscribed"
        await svc.stop_chain("ait-hub")
        assert svc.get_chain_status()[0]["status"] == "disconnected"
        await svc.stop_all()

    @pytest.mark.asyncio
    async def test_event_updates_cache(self) -> None:
        from trading_service.services.offer_subscription_service import OfferSubscriptionService

        cache = OfferCache()
        svc = OfferSubscriptionService(cache=cache)
        await svc.start_chain("ait-hub")

        offer = _make_offer()
        event = _make_event("created", offer=offer)
        await svc.inject_event(event)

        cached = cache.get_offer("offer-1")
        assert cached is not None
        assert cached.offer_id == "offer-1"
        assert cached.chain_id == "ait-hub"
        await svc.stop_all()

    @pytest.mark.asyncio
    async def test_deleted_event_removes_from_cache(self) -> None:
        from trading_service.services.offer_subscription_service import OfferSubscriptionService

        cache = OfferCache()
        svc = OfferSubscriptionService(cache=cache)
        await svc.start_chain("ait-hub")

        offer = _make_offer()
        await svc.inject_event(_make_event("created", offer=offer))
        assert cache.get_offer("offer-1") is not None

        await svc.inject_event(_make_event("deleted", offer_id="offer-1", offer=None))
        assert cache.get_offer("offer-1") is None
        await svc.stop_all()

    @pytest.mark.asyncio
    async def test_event_count_tracking(self) -> None:
        from trading_service.services.offer_subscription_service import OfferSubscriptionService

        svc = OfferSubscriptionService()
        await svc.start_chain("ait-hub")

        offer = _make_offer()
        await svc.inject_event(_make_event("created", offer=offer))
        await svc.inject_event(_make_event("updated", offer=offer, offer_id="offer-1"))

        status = svc.get_chain_status()
        assert status[0]["event_count"] == 2
        assert status[0]["last_event"] != ""
        await svc.stop_all()

    @pytest.mark.asyncio
    async def test_callback_invoked(self) -> None:
        from trading_service.services.offer_subscription_service import OfferSubscriptionService

        received: list[OfferEvent] = []

        async def on_event(event: OfferEvent) -> None:
            received.append(event)

        svc = OfferSubscriptionService(on_event_callback=on_event)
        await svc.start_chain("ait-hub")

        offer = _make_offer()
        await svc.inject_event(_make_event("created", offer=offer))
        assert len(received) == 1
        assert received[0].offer_id == "offer-1"
        await svc.stop_all()


# ---------------------------------------------------------------------------
# OfferNotificationService tests
# ---------------------------------------------------------------------------


class TestOfferNotificationService:
    @pytest.mark.asyncio
    async def test_register_and_unregister(self) -> None:
        from trading_service.services.offer_notification_service import OfferNotificationService

        svc = OfferNotificationService(debounce_ms=100)
        sub = OfferSubscription(chain_id="ait-hub")
        await svc.register_subscriber("sub-1", sub)
        assert svc.subscriber_count == 1
        assert "sub-1" in svc.get_subscriptions()
        await svc.unregister_subscriber("sub-1")
        assert svc.subscriber_count == 0

    @pytest.mark.asyncio
    async def test_matching_events_collected(self) -> None:
        from trading_service.services.offer_notification_service import OfferNotificationService

        svc = OfferNotificationService(debounce_ms=500)
        sub = OfferSubscription(chain_id="ait-hub", service_type="gpu_market")
        await svc.register_subscriber("sub-1", sub)

        offer = _make_offer()  # service_type defaults to "gpu_market"
        event = _make_event("created", offer=offer)
        await svc.process_event(event)

        # Pending events should have 1 entry
        assert len(svc._pending.get("sub-1", [])) == 1  # noqa: SLF001
        await svc.unregister_subscriber("sub-1")

    @pytest.mark.asyncio
    async def test_non_matching_events_filtered(self) -> None:
        from trading_service.services.offer_notification_service import OfferNotificationService

        svc = OfferNotificationService(debounce_ms=500)
        sub = OfferSubscription(chain_id="ait-hub", max_price=3.0)
        await svc.register_subscriber("sub-1", sub)

        offer = _make_offer(price=10.0)  # price exceeds max_price
        event = _make_event("created", offer=offer)
        await svc.process_event(event)

        assert len(svc._pending.get("sub-1", [])) == 0  # noqa: SLF001
        await svc.unregister_subscriber("sub-1")

    @pytest.mark.asyncio
    async def test_debounced_batch_notification(self) -> None:
        from trading_service.services.offer_notification_service import OfferNotificationService

        received: list[OfferNotification] = []

        async def on_notify(notification: OfferNotification) -> None:
            received.append(notification)

        svc = OfferNotificationService(debounce_ms=50)
        sub = OfferSubscription(chain_id="ait-hub")
        await svc.register_subscriber("sub-1", sub, on_notify)

        offer1 = _make_offer(offer_id="offer-1")
        offer2 = _make_offer(offer_id="offer-2")
        await svc.process_event(_make_event("created", offer=offer1, offer_id="offer-1"))
        await svc.process_event(_make_event("created", offer=offer2, offer_id="offer-2"))

        # Wait for debounce to fire
        await asyncio.sleep(0.15)
        assert len(received) == 1
        assert received[0].batch_size == 2
        await svc.unregister_subscriber("sub-1")

    @pytest.mark.asyncio
    async def test_flush_all(self) -> None:
        from trading_service.services.offer_notification_service import OfferNotificationService

        received: list[OfferNotification] = []

        async def on_notify(notification: OfferNotification) -> None:
            received.append(notification)

        svc = OfferNotificationService(debounce_ms=10000)  # long debounce
        sub = OfferSubscription(chain_id="ait-hub")
        await svc.register_subscriber("sub-1", sub, on_notify)

        offer = _make_offer()
        await svc.process_event(_make_event("created", offer=offer))

        await svc.flush_all()
        assert len(received) == 1
        assert received[0].batch_size == 1
        await svc.close()


# ---------------------------------------------------------------------------
# OfferSearchService tests
# ---------------------------------------------------------------------------


class TestOfferSearchService:
    def test_in_memory_search(self) -> None:
        from trading_service.services.offer_search_service import OfferSearchService

        svc = OfferSearchService(enabled=False)  # force in-memory
        offer1 = _make_offer(offer_id="gpu-a100", price=5.0)
        offer2 = _make_offer(offer_id="gpu-v100", price=3.0, chain_id="ait-island1")
        svc.index_offer(offer1)
        svc.index_offer(offer2)

        results = svc.search(chain_id="ait-hub")
        assert len(results) == 1
        assert results[0].offer_id == "gpu-a100"

        results = svc.search(min_price=4.0)
        assert len(results) == 1
        assert results[0].offer_id == "gpu-a100"

        results = svc.search(query="v100")
        assert len(results) == 1
        assert results[0].offer_id == "gpu-v100"

    def test_delete_offer(self) -> None:
        from trading_service.services.offer_search_service import OfferSearchService

        svc = OfferSearchService(enabled=False)
        offer = _make_offer()
        svc.index_offer(offer)
        assert len(svc.search()) == 1
        svc.delete_offer("offer-1")
        assert len(svc.search()) == 0


# ---------------------------------------------------------------------------
# OfferSubscription matching tests
# ---------------------------------------------------------------------------


class TestOfferSubscriptionMatching:
    def test_chain_filter_matches(self) -> None:
        sub = OfferSubscription(chain_id="ait-hub")
        offer = _make_offer(chain_id="ait-hub")
        event = _make_event("created", offer=offer)
        assert sub.matches(event)

    def test_chain_filter_no_match(self) -> None:
        sub = OfferSubscription(chain_id="ait-island1")
        offer = _make_offer(chain_id="ait-hub")
        event = _make_event("created", offer=offer)
        assert not sub.matches(event)

    def test_price_filter(self) -> None:
        sub = OfferSubscription(min_price=2.0, max_price=8.0)
        offer = _make_offer(price=5.0)
        event = _make_event("created", offer=offer)
        assert sub.matches(event)

        offer_expensive = _make_offer(price=10.0)
        event_expensive = _make_event("created", offer=offer_expensive)
        assert not sub.matches(event_expensive)

    def test_deleted_event_matches_chain_only(self) -> None:
        sub = OfferSubscription(chain_id="ait-hub", service_type="gpu_market")
        event = _make_event("deleted", offer=None)
        assert sub.matches(event)

    def test_region_filter(self) -> None:
        sub = OfferSubscription(region="us-east")
        offer = _make_offer()
        event = _make_event("created", offer=offer)
        assert sub.matches(event)

        offer_west = SyncedOffer(
            offer_id="offer-west",
            chain_id="ait-hub",
            provider="p",
            service_type="gpu_market",
            price=5.0,
            quantity=1,
            status="available",
            attributes={"region": "us-west"},
        )
        event_west = _make_event("created", offer=offer_west, offer_id="offer-west")
        assert not sub.matches(event_west)


# ---------------------------------------------------------------------------
# OfferEvent serialization tests
# ---------------------------------------------------------------------------


class TestOfferEventSerialization:
    def test_to_dict_with_offer(self) -> None:
        offer = _make_offer()
        event = _make_event("created", offer=offer)
        data = event.to_dict()
        assert data["event_type"] == "created"
        assert data["offer_id"] == "offer-1"
        assert data["offer"] is not None
        assert data["offer"]["offer_id"] == "offer-1"

    def test_to_dict_without_offer(self) -> None:
        event = _make_event("deleted", offer=None)
        data = event.to_dict()
        assert data["offer"] is None
        assert data["event_type"] == "deleted"

    def test_from_dict_roundtrip(self) -> None:
        offer = _make_offer()
        event = _make_event("updated", offer=offer)
        data = event.to_dict()
        restored = OfferEvent.from_dict(data)
        assert restored.event_type == "updated"
        assert restored.offer_id == "offer-1"
        assert restored.offer is not None
        assert restored.offer.price == 5.0

    def test_notification_build_and_serialize(self) -> None:
        offer = _make_offer()
        events = [_make_event("created", offer=offer), _make_event("updated", offer=offer)]
        notification = OfferNotification.build(events, chain_id="ait-hub")
        assert notification.batch_size == 2
        assert notification.chain_id == "ait-hub"
        data = notification.to_dict()
        assert data["batch_size"] == 2
        assert len(data["events"]) == 2


# ---------------------------------------------------------------------------
# CLI smoke tests
# ---------------------------------------------------------------------------


class TestCLICommands:
    def test_watch_command_exists(self) -> None:
        from click.testing import CliRunner

        from aitbc_cli.commands.trade import trade

        runner = CliRunner()
        result = runner.invoke(trade, ["watch", "--help"])
        assert result.exit_code == 0
        assert "Watch for new trading offers" in result.output

    def test_subscription_status_command_exists(self) -> None:
        from click.testing import CliRunner

        from aitbc_cli.commands.trade import trade

        runner = CliRunner()
        result = runner.invoke(trade, ["subscription-status", "--help"])
        assert result.exit_code == 0
        assert "subscription status" in result.output.lower()

    def test_search_command_exists(self) -> None:
        from click.testing import CliRunner

        from aitbc_cli.commands.trade import trade

        runner = CliRunner()
        result = runner.invoke(trade, ["search", "--help"])
        assert result.exit_code == 0
        assert "search trading offers" in result.output.lower()


# ---------------------------------------------------------------------------
# WebSocket endpoint tests (using FastAPI TestClient)
# ---------------------------------------------------------------------------


class TestWebSocketEndpoint:
    def test_subscribe_lease_endpoint(self) -> None:
        from fastapi.testclient import TestClient

        from trading_service.main import app

        client = TestClient(app, headers={"X-Trading-Api-Key": "test-trading-key"})
        response = client.post(
            "/v1/trading/offers/subscribe",
            json={"node_id": "test-node", "chain_id": "ait-hub"},
        )
        assert response.status_code == 200
        data = response.json()
        assert data["node_id"] == "test-node"
        assert data["chain_id"] == "ait-hub"
        assert "expiry" in data

    def test_heartbeat_endpoint(self) -> None:
        from fastapi.testclient import TestClient

        from trading_service.main import app

        client = TestClient(app, headers={"X-Trading-Api-Key": "test-trading-key"})
        # Fresh node_id: an active lease now requires its bearer token (#3028),
        # so heartbeat tests use a node_id no earlier test has leased.
        response = client.post(
            "/v1/trading/offers/heartbeat",
            json={"node_id": "test-node-heartbeat-fresh", "chain_id": "ait-hub"},
        )
        assert response.status_code == 200
        data = response.json()
        assert data["renewed"] is True
        assert data["lease_token"]

    def test_subscription_status_endpoint(self) -> None:
        from fastapi.testclient import TestClient

        from trading_service.main import app

        client = TestClient(app, headers={"X-Trading-Api-Key": "test-trading-key"})
        response = client.get("/v1/trading/offers/subscription-status")
        assert response.status_code == 200
        assert isinstance(response.json(), list)

    def test_search_endpoint(self) -> None:
        from fastapi.testclient import TestClient

        from trading_service.main import app

        client = TestClient(app, headers={"X-Trading-Api-Key": "test-trading-key"})
        response = client.get("/v1/trading/offers/search", params={"q": "gpu", "limit": 10})
        assert response.status_code == 200
        assert isinstance(response.json(), list)

    def test_search_rejects_bad_price_bounds(self) -> None:
        """#1608: NaN/negative/huge/inverted price filters are 400s, not 500s."""
        from fastapi.testclient import TestClient

        from trading_service.main import app

        client = TestClient(app, headers={"X-Trading-Api-Key": "test-trading-key"})
        for params in (
            {"min_price": "-1"},
            {"min_price": "0", "max_price": "1000000000000001"},
            {"min_price": "10", "max_price": "1"},
        ):
            response = client.get("/v1/trading/offers/search", params=params)
            assert response.status_code == 400, params
        # FastAPI's Decimal parser rejects literal NaN before the handler;
        # either way it is a client error, never a 500.
        response = client.get("/v1/trading/offers/search", params={"max_price": "NaN"})
        assert response.status_code in (400, 422)

    def test_subscribe_missing_node_id(self) -> None:
        from fastapi.testclient import TestClient

        from trading_service.main import app

        client = TestClient(app, headers={"X-Trading-Api-Key": "test-trading-key"})
        response = client.post(
            "/v1/trading/offers/subscribe",
            json={"chain_id": "ait-hub"},
        )
        assert response.status_code == 400


# ---------------------------------------------------------------------------
# WebSocket lease lifecycle tests — connection-scoped cleanup (B19 fix)
# ---------------------------------------------------------------------------


def _wait_for(condition, timeout: float = 2.0) -> bool:
    """Poll until condition() is true; the app's cleanup runs async on the portal."""
    import time

    deadline = time.time() + timeout
    while time.time() < deadline:
        if condition():
            return True
        time.sleep(0.01)
    return condition()


class TestWebSocketLeaseLifecycle:
    """Leases are keyed by node_id and shared by all of a node's sockets.

    Revoking on any single disconnect used to kill sibling connections;
    the refcount must hold the lease until the node's last socket closes.
    """

    def _subscribe(self, client, node_id: str, lease_token: str | None = None):
        """Open a WS and complete the handshake. Returns ``(ws, ack)``.

        ``lease_token`` must be supplied when the node_id already holds an
        active lease (#3028) — take it from the first connect's ack.
        """
        frame: dict = {"node_id": node_id, "chain_id": "ait-hub"}
        if lease_token is not None:
            frame["lease_token"] = lease_token
        ws = client.websocket_connect("/v1/trading/offers/subscribe/ws")
        ws.__enter__()
        ws.send_json(frame)
        ack = ws.receive_json()
        assert ack["status"] == "subscribed"
        return ws, ack

    def test_event_callback_wired_once_not_per_connection(self, client) -> None:
        """The shared event hook is set at service construction; connecting
        a socket must not overwrite it with a per-connection closure."""
        from trading_service.state import _forward_events_to_notifications, get_subscription_service

        svc = get_subscription_service()
        assert svc._on_event is _forward_events_to_notifications
        ws, _ack = self._subscribe(client, "ws-node-callback")
        assert svc._on_event is _forward_events_to_notifications
        ws.__exit__(None, None, None)

    def test_two_connections_share_lease_until_last_close(self, client) -> None:
        from unittest.mock import AsyncMock, patch

        from trading_service.routers import subscriptions as subs
        from trading_service.state import get_subscription_service

        svc = get_subscription_service()
        node_id = "ws-node-shared"
        subs._ws_connections_by_node.pop(node_id, None)

        with patch.object(svc, "revoke_lease", new=AsyncMock(wraps=svc.revoke_lease)) as revoke:
            ws1, ack1 = self._subscribe(client, node_id)
            # Second socket for the same node_id must present the lease
            # bearer token issued to the first (#3028).
            ws2, _ack2 = self._subscribe(client, node_id, lease_token=ack1["lease_token"])
            assert subs._ws_connections_by_node[node_id] == 2

            ws2.__exit__(None, None, None)
            assert _wait_for(lambda: subs._ws_connections_by_node.get(node_id) == 1)
            # Sibling still open — the shared lease must not be revoked.
            assert revoke.await_count == 0

            ws1.__exit__(None, None, None)
            assert _wait_for(lambda: node_id not in subs._ws_connections_by_node)
            assert revoke.await_count == 1

    def test_subscribers_registered_per_connection(self, client) -> None:
        """Two sockets from one node register distinct subscribers so the
        second does not clobber the first's notification callback."""
        from trading_service.routers import subscriptions as subs
        from trading_service.state import get_notification_service

        node_id = "ws-node-distinct"
        subs._ws_connections_by_node.pop(node_id, None)
        notif = get_notification_service()

        ws1, ack1 = self._subscribe(client, node_id)
        ws2, _ack2 = self._subscribe(client, node_id, lease_token=ack1["lease_token"])
        matching = [k for k in notif._subscribers if k.startswith(f"{node_id}:")]  # noqa: SLF001
        assert len(matching) == 2

        ws2.__exit__(None, None, None)
        assert _wait_for(
            lambda: len([k for k in notif._subscribers if k.startswith(f"{node_id}:")]) == 1  # noqa: SLF001
        )
        ws1.__exit__(None, None, None)

    def test_invalid_lease_closes_socket(self, client) -> None:
        from unittest.mock import AsyncMock, patch

        from starlette.websockets import WebSocketDisconnect

        from trading_service.routers import subscriptions as subs
        from trading_service.state import get_subscription_service

        svc = get_subscription_service()
        node_id = "ws-node-invalid-lease"
        subs._ws_connections_by_node.pop(node_id, None)

        with patch.object(svc, "validate_lease", new=AsyncMock(return_value=False)):
            ws, _ack = self._subscribe(client, node_id)
            ws.send_json({"type": "pong"})
            assert ws.receive_json() == {"error": "lease expired"}
            with pytest.raises(WebSocketDisconnect):
                ws.receive_json()
            ws.__exit__(None, None, None)

    def test_lease_renewal_failure_keeps_connection(self, client, monkeypatch) -> None:
        from unittest.mock import AsyncMock, patch

        from trading_service.config import settings
        from trading_service.routers import subscriptions as subs
        from trading_service.state import get_subscription_service

        svc = get_subscription_service()
        node_id = "ws-node-renewal"
        subs._ws_connections_by_node.pop(node_id, None)
        monkeypatch.setattr(settings, "offer_subscription_heartbeat_seconds", 0.05)

        with patch.object(svc, "renew_lease", new=AsyncMock(side_effect=RuntimeError("redis down"))):
            ws, _ack = self._subscribe(client, node_id)
            # The heartbeat survives the renewal failure and still sends a ping.
            msg = ws.receive_json()
            assert msg["type"] == "ping"
            ws.__exit__(None, None, None)

    def test_lease_validation_error_tolerated(self, client) -> None:
        from unittest.mock import AsyncMock, patch

        from trading_service.routers import subscriptions as subs
        from trading_service.state import get_subscription_service

        svc = get_subscription_service()
        node_id = "ws-node-validate-err"
        subs._ws_connections_by_node.pop(node_id, None)

        with patch.object(svc, "validate_lease", new=AsyncMock(side_effect=RuntimeError("boom"))):
            ws, _ack = self._subscribe(client, node_id)
            ws.send_json({"type": "pong"})
            # Validation errors are tolerated; the socket stays open for more.
            ws.send_json({"type": "pong"})
            assert subs._ws_connections_by_node.get(node_id) == 1
            ws.__exit__(None, None, None)

    def test_colon_in_node_id_cannot_steal_sibling_lease(self, client) -> None:
        """A node_id containing ':' must not confuse the refcount cleanup.

        subscriber_id embeds chain_id and a token after the node_id, so the
        disconnect path must use the bound node_id — re-parsing it out of
        subscriber_id would decrement and revoke a different node's lease.
        """
        from unittest.mock import AsyncMock, patch

        from trading_service.routers import subscriptions as subs
        from trading_service.state import get_subscription_service

        svc = get_subscription_service()
        victim = "ws-node-colon-victim"
        forged = f"{victim}:forged"
        subs._ws_connections_by_node.pop(victim, None)
        subs._ws_connections_by_node.pop(forged, None)

        with patch.object(svc, "revoke_lease", new=AsyncMock(wraps=svc.revoke_lease)) as revoke:
            ws_victim, _v = self._subscribe(client, victim)
            ws_forged, _f = self._subscribe(client, forged)
            assert subs._ws_connections_by_node[victim] == 1
            assert subs._ws_connections_by_node[forged] == 1

            ws_forged.__exit__(None, None, None)
            assert _wait_for(lambda: forged not in subs._ws_connections_by_node)
            # The forged socket's close must not touch the victim's lease.
            assert subs._ws_connections_by_node.get(victim) == 1
            assert revoke.await_count == 1
            assert revoke.await_args.args[0] == forged

            ws_victim.__exit__(None, None, None)
            assert _wait_for(lambda: victim not in subs._ws_connections_by_node)
            assert revoke.await_count == 2
            assert revoke.await_args.args[0] == victim


class TestReconnectLoopJitter:
    """AUDIT-RETRY (#1576): the gossip reconnect loop must jitter its fixed
    interval so a fleet does not re-subscribe in lockstep."""

    @pytest.mark.asyncio
    async def test_reconnect_interval_is_jittered(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import random
        from unittest.mock import AsyncMock

        from trading_service.config import settings
        from trading_service.services.offer_subscription_service import OfferSubscriptionService

        interval = 0.05
        monkeypatch.setattr(settings, "subscription_reconnect_interval_seconds", interval, raising=False)

        svc = OfferSubscriptionService()
        svc._running = True
        svc._attempt_reconnect = AsyncMock()  # type: ignore[method-assign]
        svc._poll_chain = AsyncMock()  # type: ignore[method-assign]

        real_sleep = asyncio.sleep
        delays: list[float] = []

        async def recording_sleep(delay: float) -> None:
            if len(delays) < 30:
                delays.append(delay)
            await real_sleep(0)

        monkeypatch.setattr(asyncio, "sleep", recording_sleep)
        # Keep jitter deterministic-ish but exercise both bounds via real RNG.
        random.seed(0)

        task = asyncio.create_task(svc._reconnect_loop("ait-hub"))
        try:
            for _ in range(200):
                if len(delays) >= 5:
                    break
                await real_sleep(0.01)
        finally:
            svc._running = False
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

        assert len(delays) >= 3
        lo, hi = interval * 0.8, interval * 1.2
        assert all(lo <= d <= hi for d in delays), delays
        assert svc._attempt_reconnect.await_count >= 1


class TestStaleEventGuard1696:
    @staticmethod
    def _ev(kind, ts, offer=None):
        return OfferEvent(event_type=kind, offer_id="offer-1", chain_id="ait-hub", offer=offer, timestamp=ts, source="test")

    @pytest.mark.asyncio
    async def test_replayed_old_delete_dropped_when_guard_on(self, monkeypatch) -> None:
        from trading_service.config import settings
        from trading_service.services.offer_subscription_service import OfferSubscriptionService

        monkeypatch.setattr(settings, "offer_event_stale_guard_enabled", True)
        cache = OfferCache()
        svc = OfferSubscriptionService(cache=cache)
        await svc.start_chain("ait-hub")
        await svc.inject_event(self._ev("deleted", "2026-11-11T10:00:00+00:00"))
        await svc.inject_event(self._ev("created", "2026-11-11T10:05:00+00:00", _make_offer()))
        await svc.inject_event(self._ev("deleted", "2026-11-11T10:00:00+00:00"))  # replay of the old delete
        assert cache.get_offer("offer-1", "ait-hub") is not None
        await svc.inject_event(self._ev("deleted", "2026-11-11T10:05:00+00:00"))  # equal timestamp still applies
        assert cache.get_offer("offer-1", "ait-hub") is None

    @pytest.mark.asyncio
    async def test_guard_off_applies_old_event(self, monkeypatch) -> None:
        """Explicit opt-out still applies replayed events — the #3061
        default flip does not remove the escape hatch."""
        from trading_service.config import settings
        from trading_service.services.offer_subscription_service import OfferSubscriptionService

        monkeypatch.setattr(settings, "offer_event_stale_guard_enabled", False)
        cache = OfferCache()
        svc = OfferSubscriptionService(cache=cache)
        await svc.start_chain("ait-hub")
        await svc.inject_event(self._ev("created", "2026-11-11T10:05:00+00:00", _make_offer()))
        await svc.inject_event(self._ev("deleted", "2026-11-11T10:00:00+00:00"))
        assert cache.get_offer("offer-1", "ait-hub") is None

    @pytest.mark.asyncio
    async def test_unparseable_timestamp_never_dropped(self, monkeypatch) -> None:
        from trading_service.config import settings
        from trading_service.services.offer_subscription_service import OfferSubscriptionService

        monkeypatch.setattr(settings, "offer_event_stale_guard_enabled", True)
        cache = OfferCache()
        svc = OfferSubscriptionService(cache=cache)
        await svc.start_chain("ait-hub")
        await svc.inject_event(self._ev("created", "2026-11-11T10:05:00+00:00", _make_offer()))
        await svc.inject_event(self._ev("deleted", ""))
        assert cache.get_offer("offer-1", "ait-hub") is None


class TestPublishEventScheduling:
    @pytest.mark.asyncio
    async def test_publish_event_routes_through_create_task_with_logging(self, monkeypatch) -> None:
        """#3868: the sync publish_event fallback must use
        create_task_with_logging (strong ref + failure logging), not a bare
        ensure_future that can be GC'd mid-flight."""
        import trading_service.services.offer_subscription_service as mod
        from trading_service.services.offer_subscription_service import OfferSubscriptionService

        scheduled: list[str] = []

        def _fake_create(coro, *, name):
            coro.close()
            scheduled.append(name)

        monkeypatch.setattr(mod, "create_task_with_logging", _fake_create)

        published: list[tuple[str, object]] = []

        class _FakeGossip:
            async def publish_local(self, topic: str, message: object) -> None:
                published.append((topic, message))

        svc = OfferSubscriptionService(gossip_client=_FakeGossip())
        event = _make_event("created", chain_id="ait-pin")
        svc.publish_event(event)

        assert scheduled == ["publish_local-offers.ait-pin"]
        # The fake helper closed the coroutine, so publish_local never ran —
        # the pin is the scheduling path, not delivery.
        assert published == []
