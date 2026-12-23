r"""Offer subscription WebSocket client (v0.8.2 §A2).

Async WebSocket client for real-time offer change streaming from the
trading service. Follows the same reconnection and lease pattern as
``apps/blockchain-node/src/aitbc_chain/subscription_client.py`` but is
blockchain-agnostic — it yields ``OfferEvent``\ s to the caller rather
than importing blocks.

Lifecycle per chain:
    SUBSCRIBED → RECONNECTING (on disconnect) → SUBSCRIBED (reconnect)
               → POLLING_FALLBACK (max reconnect attempts exceeded)

Reconnection:
    - WebSocket disconnect → retry after ``reconnect_delay_seconds`` (default 5s)
    - Other errors → fall back to polling (v0.8.1 ``OfferSyncClient``)
      after ``max_reconnect_attempts`` (default 3)

The client is async-iterator based: ``async for event in client.subscribe(...)``.
This keeps the consumer simple and lets the client own reconnection
internally without surfacing it to the caller.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from collections.abc import AsyncIterator
from typing import Any

import httpx
import websockets
from websockets.exceptions import ConnectionClosed, InvalidStatus, WebSocketException

from aitbc.async_tasks import create_task_with_logging

from .offer_types import OfferEventType
from .offer_client import OfferSyncClient
from .offer_types import OfferDiscoveryRequest, SyncedOffer
from .subscription_types import (
    OfferEvent,
    OfferNotification,
    OfferSubscription,
    SubscriptionStatus,
)

logger = logging.getLogger(__name__)


class OfferSubscriptionClient:
    """WebSocket client for real-time offer change streaming.

    Wraps the trading service offer subscription endpoints:
    - ``POST /v1/trading/offers/subscribe`` — register, get lease
    - ``POST /v1/trading/offers/heartbeat`` — extend lease
    - ``WS  /v1/trading/offers/subscribe/ws`` — stream offer events

    The client mirrors the lease-based auth pattern from
    ``apps/blockchain-node/src/aitbc_chain/subscription_client.py``:
    an initial HTTP POST obtains a lease, then a WebSocket connection
    streams events. On disconnect the client reconnects automatically;
    after ``max_reconnect_attempts`` failures it falls back to polling
    via ``OfferSyncClient`` (v0.8.1).
    """

    def __init__(
        self,
        rpc_url: str = "http://localhost:8104",
        node_id: str = "trading-client",
        reconnect_delay_seconds: float = 5.0,
        max_reconnect_attempts: int = 3,
        heartbeat_interval_seconds: float = 60.0,
        lease_renewal_threshold_seconds: float = 300.0,
        http_timeout: float = 30.0,
        poll_interval_seconds: float = 5.0,
        api_key: str | None = None,
    ) -> None:
        self._rpc_url = rpc_url.rstrip("/")
        # WebSocket URL derived from the HTTP base URL.
        self._ws_url = self._rpc_url.replace("http://", "ws://").replace("https://", "wss://")
        self._node_id = node_id
        self._reconnect_delay = reconnect_delay_seconds
        self._max_reconnect_attempts = max_reconnect_attempts
        self._heartbeat_interval = heartbeat_interval_seconds
        self._lease_renewal_threshold = lease_renewal_threshold_seconds
        self._http_timeout = http_timeout
        self._poll_interval = poll_interval_seconds
        self._api_key = api_key or os.environ.get("TRADING_API_KEY") or None
        # #3028: bearer token bound to this node_id's server-side lease.
        # Issued by POST /v1/trading/offers/subscribe (or the WS ack) and
        # required on heartbeat/renew and WS subscribe while the lease is
        # active. ``node_id`` is self-asserted, so the shared API key alone
        # no longer authorizes driving another node's lease.
        self._lease_token: str | None = None
        self._http_client: httpx.AsyncClient | None = None
        # Guards concurrent mutation of _lease_expiry, _status, and _subscriptions.
        self._lock = asyncio.Lock()
        # Per-chain lease expiry timestamps (epoch seconds).
        self._lease_expiry: dict[str, float] = {}
        # Per-chain subscription status.
        self._status: dict[str, SubscriptionStatus] = {}
        # Active subscriptions: chain_id -> OfferSubscription filter.
        self._subscriptions: dict[str, OfferSubscription] = {}
        self._running = False

    # ------------------------------------------------------------------
    # Properties / introspection
    # ------------------------------------------------------------------

    @property
    def rpc_url(self) -> str:
        """The base HTTP URL for the trading service."""
        return self._rpc_url

    @property
    def node_id(self) -> str:
        """The node ID used for lease registration."""
        return self._node_id

    def get_subscription_status(self) -> dict[str, str]:
        """Get per-chain subscription status as string values.

        Returns a mapping of ``chain_id`` → ``SubscriptionStatus`` value
        for every chain with an active or recent subscription.
        """
        return {cid: status.value for cid, status in self._status.items()}

    def get_lease_remaining(self, chain_id: str) -> int:
        """Get remaining lease time in seconds for a chain."""
        return int(max(0.0, self._lease_expiry.get(chain_id, 0.0) - time.time()))

    # ------------------------------------------------------------------
    # HTTP lease management
    # ------------------------------------------------------------------

    def _ensure_http(self) -> httpx.AsyncClient:
        if self._http_client is None:
            self._http_client = httpx.AsyncClient(
                base_url=self._rpc_url,
                timeout=self._http_timeout,
                headers={"X-Trading-Api-Key": self._api_key} if self._api_key else None,
            )
        return self._http_client

    async def _register_lease(self, chain_id: str, filters: dict[str, Any]) -> bool:
        """Register a subscription and obtain a lease from the trading service.

        Mirrors ``POST /rpc/subscribe`` in the blockchain-node pattern.
        Returns True on success, False on failure.
        """
        payload: dict[str, Any] = {
            "node_id": self._node_id,
            "chain_id": chain_id,
            "transport": "websocket",
        }
        if self._lease_token:
            payload["lease_token"] = self._lease_token
        if filters:
            payload["filters"] = filters
        try:
            resp = await self._ensure_http().post("/v1/trading/offers/subscribe", json=payload)
            resp.raise_for_status()
            data = resp.json()
            # The server returns the plaintext token only when it issued a
            # new lease; keep the stored one on renewal responses.
            if data.get("lease_token"):
                self._lease_token = str(data["lease_token"])
            async with self._lock:
                self._lease_expiry[chain_id] = float(data.get("expiry", 0.0))
            logger.info(
                "Obtained offer subscription lease for chain %s (expiry=%s)",
                chain_id,
                self._lease_expiry[chain_id],
            )
            return True
        except httpx.HTTPStatusError as e:
            if e.response.status_code in (401, 403):
                logger.error(
                    "Offer lease request rejected with HTTP %s for %s — check the trading API key",
                    e.response.status_code,
                    chain_id,
                )
                raise
            logger.warning("Failed to obtain offer subscription lease for %s: %s", chain_id, e)
            return False
        except (httpx.HTTPError, ValueError, TypeError, RuntimeError, OSError, asyncio.TimeoutError) as e:
            logger.warning("Failed to obtain offer subscription lease for %s: %s", chain_id, e)
            return False

    async def _renew_lease(self, chain_id: str) -> bool:
        """Renew the lease for a chain via heartbeat.

        Mirrors ``POST /rpc/heartbeat`` in the blockchain-node pattern.
        """
        try:
            heartbeat_payload: dict[str, Any] = {"node_id": self._node_id, "chain_id": chain_id}
            if self._lease_token:
                heartbeat_payload["lease_token"] = self._lease_token
            resp = await self._ensure_http().post(
                "/v1/trading/offers/heartbeat",
                json=heartbeat_payload,
            )
            resp.raise_for_status()
            data = resp.json()
            if data.get("lease_token"):
                self._lease_token = str(data["lease_token"])
            async with self._lock:
                self._lease_expiry[chain_id] = float(data.get("expiry", 0.0))
            return True
        except httpx.HTTPStatusError as e:
            log = logger.error if e.response.status_code in (401, 403) else logger.warning
            log("Failed to renew offer subscription lease for %s: %s", chain_id, e)
            return False
        except (httpx.HTTPError, ValueError, TypeError, RuntimeError, OSError, asyncio.TimeoutError) as e:
            logger.warning("Failed to renew offer subscription lease for %s: %s", chain_id, e)
            return False

    async def _heartbeat_loop(self, chain_id: str) -> None:
        """Background loop that renews the lease before it expires."""
        while True:
            async with self._lock:
                if not (self._running and chain_id in self._subscriptions):
                    break
                remaining = self.get_lease_remaining(chain_id)
            if remaining < self._lease_renewal_threshold:
                await self._renew_lease(chain_id)
            await asyncio.sleep(self._heartbeat_interval)

    # ------------------------------------------------------------------
    # Subscription
    # ------------------------------------------------------------------

    async def subscribe(
        self,
        chain_id: str,
        subscription: OfferSubscription | None = None,
    ) -> AsyncIterator[OfferEvent]:
        r"""Subscribe to offer change events for a chain.

        Yields ``OfferEvent``\ s as they arrive over the WebSocket. The
        call blocks (cooperatively) until the consumer breaks out of the
        loop or ``close()`` is called. On disconnect the client
        reconnects automatically; after ``max_reconnect_attempts``
        failures it falls back to polling via ``OfferSyncClient`` and
        continues yielding events.

        Args:
            chain_id: The chain to subscribe to.
            subscription: Optional filter set. If omitted, a subscription
                scoped to ``chain_id`` with no other filters is used.
        """
        sub = subscription or OfferSubscription(chain_id=chain_id)
        async with self._lock:
            self._subscriptions[chain_id] = sub
            self._status[chain_id] = SubscriptionStatus.SUBSCRIBED
            self._running = True

        filters = sub.to_filters_dict()
        # Always include chain_id in the first message (defense-in-depth,
        # matching how block messages redundantly include chain_id).
        filters["chain_id"] = chain_id

        obtained_lease = await self._register_lease(chain_id, filters)
        if not obtained_lease:
            # No lease — go straight to polling fallback if enabled.
            async with self._lock:
                self._status[chain_id] = SubscriptionStatus.POLLING_FALLBACK

        # Start lease renewal in the background.
        heartbeat_task = create_task_with_logging(self._heartbeat_loop(chain_id), name=f"subscription_heartbeat_{chain_id}")
        try:
            if self._status[chain_id] == SubscriptionStatus.SUBSCRIBED:
                async for event in self._ws_stream(chain_id, filters):
                    yield event
            else:
                # Polling fallback path.
                async for event in self._polling_fallback(chain_id, sub):
                    yield event
        finally:
            heartbeat_task.cancel()
            try:
                await heartbeat_task
            except asyncio.CancelledError:
                pass
            async with self._lock:
                self._status[chain_id] = SubscriptionStatus.DISCONNECTED

    def _ws_first_message(self, chain_id: str, filters: dict[str, Any]) -> str:
        """First WS frame: subscription config plus the lease bearer token
        (#3028) when one is bound to this node_id's lease."""
        payload: dict[str, Any] = {
            "node_id": self._node_id,
            "chain_id": chain_id,
            "transport": "websocket",
            "filters": filters,
        }
        if self._lease_token:
            payload["lease_token"] = self._lease_token
        return json.dumps(payload)

    async def _ws_stream(self, chain_id: str, filters: dict[str, Any]) -> AsyncIterator[OfferEvent]:
        """Yield events from the WebSocket, reconnecting on disconnect."""
        ws_url = f"{self._ws_url}/v1/trading/offers/subscribe/ws"
        ws_headers = self._ws_headers()
        reconnect_attempts = 0
        use_polling_fallback = False
        while self._stream_active(chain_id):
            try:
                async with websockets.connect(
                    ws_url,
                    ping_interval=20,
                    ping_timeout=30,
                    additional_headers=ws_headers,
                ) as websocket:
                    # #5175: the first frame is built per-connect — the lease
                    # token it carries must be the newest one adopted, not a
                    # frame frozen before the reconnect loop with a dead token.
                    await websocket.send(self._ws_first_message(chain_id, filters))
                    async with self._lock:
                        self._status[chain_id] = SubscriptionStatus.SUBSCRIBED
                    reconnect_attempts = 0
                    logger.info("Offer subscription WebSocket connected for chain %s", chain_id)
                    async for event in self._iter_ws_messages(websocket):
                        yield event
            except ConnectionClosed:
                reconnect_attempts += 1
                if not await self._handle_ws_close(chain_id, reconnect_attempts):
                    use_polling_fallback = True
                    break
            except InvalidStatus as e:
                async for event in self._handshake_fallback(chain_id, e):
                    yield event
                return
            except (WebSocketException, ValueError, TypeError, RuntimeError, OSError, asyncio.TimeoutError) as e:
                logger.warning(
                    "Offer subscription WebSocket error for chain %s: %s, falling back to polling",
                    chain_id,
                    e,
                )
                use_polling_fallback = True
                break

        if use_polling_fallback:
            async for event in self._polling_fallback_stream(chain_id):
                yield event

    async def _handshake_fallback(self, chain_id: str, exc: InvalidStatus) -> AsyncIterator[OfferEvent]:
        """Handle a rejected WebSocket handshake.

        A rejected handshake is an HTTP response, not a WS close. 401/403
        mean the API key is missing or wrong — terminal, not transient —
        so surface it instead of dropping into a polling fallback that
        would fail identically and hide the misconfiguration. Other status
        codes fall back to polling.
        """
        if exc.response.status_code in (401, 403):
            logger.error(
                "Offer subscription handshake rejected with HTTP %s for chain %s — check the trading API key",
                exc.response.status_code,
                chain_id,
            )
            raise exc
        logger.warning(
            "Offer subscription handshake rejected with HTTP %s for chain %s, falling back to polling",
            exc.response.status_code,
            chain_id,
        )
        async for event in self._polling_fallback_stream(chain_id):
            yield event

    async def _handle_ws_close(self, chain_id: str, reconnect_attempts: int) -> bool:
        """Handle a WebSocket close: mark RECONNECTING and wait to retry.

        Returns False when reconnect attempts are exhausted and the caller
        should switch to the polling fallback.
        """
        logger.warning(
            "Offer subscription WebSocket closed for chain %s, reconnecting",
            chain_id,
        )
        async with self._lock:
            self._status[chain_id] = SubscriptionStatus.RECONNECTING
        if self._reconnect_exhausted(chain_id, reconnect_attempts):
            return False
        await asyncio.sleep(self._reconnect_delay)
        return True

    async def _polling_fallback_stream(self, chain_id: str) -> AsyncIterator[OfferEvent]:
        """Mark the chain as polling-fallback and yield its poll events."""
        async with self._lock:
            self._status[chain_id] = SubscriptionStatus.POLLING_FALLBACK
        async for event in self._polling_fallback(chain_id, self._subscriptions[chain_id]):
            yield event

    def _adopt_ws_lease_token(self, raw: Any) -> None:
        """Take over a lease token the server sends over the WebSocket (#5175).

        The subscribe ack carries the plaintext token in a frame with no
        ``event_type`` — event parsing drops it by design, so the adoption
        must happen independently. After a reconnect the server has usually
        revoked the old lease (its last socket closed) and issued a fresh
        one: dropping this frame leaves the client heartbeating a dead
        token until the lease expires. Only a non-empty string adopts —
        the explicit null of a renewal ack must not clear what is held.
        """
        data: Any = raw
        if isinstance(raw, (str, bytes)):
            try:
                data = json.loads(raw)
            except (json.JSONDecodeError, UnicodeDecodeError):
                return
        if not isinstance(data, dict):
            return
        token = data.get("lease_token")
        if isinstance(token, str) and token:
            self._lease_token = token

    async def _iter_ws_messages(self, websocket: Any) -> AsyncIterator[OfferEvent]:
        async for raw in websocket:
            await self._reply_pong_on_ping(websocket, raw)
            self._adopt_ws_lease_token(raw)
            for event in self._parse_message(raw):
                yield event

    @staticmethod
    async def _reply_pong_on_ping(websocket: Any, raw: Any) -> None:
        """Answer the server's app-level ``{"type": "ping"}`` keepalive.

        MEM-WS-BOUNDS-1 (#3903): the trading offer-WS server bounds client
        silence at ``offer_ws_receive_timeout_seconds`` and refreshes its
        liveness gate on every inbound frame — it expects a pong per ping.
        The websockets library's own ping_interval only answers *protocol*
        pings, which the server never sees via ``receive_text``; without
        this reply every subscriber would be closed ~60s after connect and
        reconnect-loop forever.
        """
        data = raw
        if isinstance(raw, (str, bytes)):
            try:
                data = json.loads(raw)
            except (json.JSONDecodeError, UnicodeDecodeError):
                return
        if isinstance(data, dict) and data.get("type") == "ping":
            await websocket.send(json.dumps({"type": "pong"}))

    def _reconnect_exhausted(self, chain_id: str, reconnect_attempts: int) -> bool:
        if reconnect_attempts > self._max_reconnect_attempts:
            logger.warning(
                "Offer subscription for chain %s exceeded max reconnect attempts, falling back to polling",
                chain_id,
            )
            return True
        return False

    def _stream_active(self, chain_id: str) -> bool:
        return self._running and chain_id in self._subscriptions

    def _ws_headers(self) -> dict[str, str] | None:
        return {"X-Trading-Api-Key": self._api_key} if self._api_key else None

    async def _polling_fallback(self, chain_id: str, sub: OfferSubscription) -> AsyncIterator[OfferEvent]:
        r"""Fall back to v0.8.1 polling-based sync.

        Periodically polls the trading service offer cache and emits
        ``OfferEvent``\ s for offers that changed since the last poll.
        This is the safety net when the WebSocket subscription is
        unavailable — it mirrors the push→pull fallback in
        ``subscription_client.py:262-276``.
        """
        logger.info("Offer subscription for chain %s using polling fallback", chain_id)
        poll_client = OfferSyncClient(self._rpc_url, timeout=int(self._http_timeout), api_key=self._api_key)
        seen_offer_ids: set[str] = set()
        last_seen: dict[str, SyncedOffer] = {}
        poll_interval = max(self._poll_interval, sub.debounce_ms / 1000.0)
        try:
            while self._running and chain_id in self._subscriptions:
                try:
                    request = OfferDiscoveryRequest(
                        source_chain=chain_id,
                        service_type=sub.service_type,
                        min_price=sub.min_price,
                        max_price=sub.max_price,
                        region=sub.region,
                        gpu_model=sub.gpu_model,
                        limit=500,
                    )
                    result = await poll_client.discover_offers(request)
                    current_ids: set[str] = set()
                    for offer in result.offers:
                        if offer.chain_id != chain_id:
                            continue
                        current_ids.add(offer.offer_id)
                        prev = last_seen.get(offer.offer_id)
                        if prev is None:
                            yield OfferEvent(
                                event_type=OfferEventType.CREATED.value,
                                offer_id=offer.offer_id,
                                chain_id=offer.chain_id,
                                offer=offer,
                                source="polling-fallback",
                            )
                        elif prev.status != offer.status or prev.price != offer.price or prev.quantity != offer.quantity:
                            yield OfferEvent(
                                event_type=OfferEventType.UPDATED.value,
                                offer_id=offer.offer_id,
                                chain_id=offer.chain_id,
                                offer=offer,
                                source="polling-fallback",
                            )
                        last_seen[offer.offer_id] = offer
                    # Detect deleted offers.
                    for deleted_id in seen_offer_ids - current_ids:
                        yield OfferEvent(
                            event_type=OfferEventType.DELETED.value,
                            offer_id=deleted_id,
                            chain_id=chain_id,
                            offer=None,
                            source="polling-fallback",
                        )
                        last_seen.pop(deleted_id, None)
                    seen_offer_ids = current_ids
                except httpx.HTTPStatusError as e:
                    if e.response.status_code in (401, 403):
                        logger.error(
                            "Offer polling rejected with HTTP %s for chain %s — check the trading API key",
                            e.response.status_code,
                            chain_id,
                        )
                        raise
                    logger.warning("Polling fallback error for chain %s: %s", chain_id, e)
                except (httpx.HTTPError, ValueError, TypeError, RuntimeError, OSError, asyncio.TimeoutError) as e:
                    logger.warning("Polling fallback error for chain %s: %s", chain_id, e)
                await asyncio.sleep(poll_interval)
        finally:
            await poll_client.close()

    def _parse_message(self, raw: Any) -> list[OfferEvent]:
        """Parse a raw WebSocket message into the events it carries.

        Tolerates str (JSON), bytes (JSON), or dict payloads. The server
        sends ``OfferNotification`` batches (``events``/``batch_size``/…),
        which unpack to their events in order; a bare single event parses
        as a one-element list. Returns an empty list for messages carrying
        no usable events (logged at debug level).
        """
        data: Any
        if isinstance(raw, str):
            try:
                data = json.loads(raw)
            except json.JSONDecodeError:
                logger.debug("Skipping non-JSON WebSocket message: %r", raw[:80])
                return []
        elif isinstance(raw, bytes):
            try:
                data = json.loads(raw.decode())
            except (json.JSONDecodeError, UnicodeDecodeError):
                logger.debug("Skipping non-JSON WebSocket message: %r", raw[:80])
                return []
        elif isinstance(raw, dict):
            data = raw
        else:
            logger.debug("Skipping unknown WebSocket message type: %s", type(raw).__name__)
            return []
        if not isinstance(data, dict):
            return []
        if "event_type" in data:
            # Bare single event — mixed-version tolerance; the server
            # always batches (#5172).
            try:
                return [OfferEvent.from_dict(data)]
            except (ValueError, TypeError, KeyError) as e:
                logger.debug("Skipping malformed single-event WebSocket message: %s", e)
                return []
        if isinstance(data.get("events"), list):
            # The server's real wire shape — OfferNotification.to_dict().
            return OfferNotification.from_dict(data).events
        logger.debug("Skipping WebSocket message without event_type or events: %s", list(data.keys()))
        return []

    # ------------------------------------------------------------------
    # Teardown
    # ------------------------------------------------------------------

    def unsubscribe(self, chain_id: str) -> None:
        """Stop subscribing to a chain.

        The active ``subscribe()`` generator will exit on its next
        iteration. Does not block — the running generator winds down
        asynchronously.
        """
        self._subscriptions.pop(chain_id, None)
        self._status[chain_id] = SubscriptionStatus.DISCONNECTED

    async def close(self) -> None:
        """Close the client and release all resources."""
        async with self._lock:
            self._running = False
            self._subscriptions.clear()
            for cid in list(self._status):
                self._status[cid] = SubscriptionStatus.DISCONNECTED
        if self._http_client is not None:
            await self._http_client.aclose()
            self._http_client = None

    def __del__(self) -> None:
        if hasattr(self, "_http_client") and self._http_client is not None:
            import warnings

            warnings.warn(f"{self.__class__.__name__} was not properly closed", stacklevel=2)
