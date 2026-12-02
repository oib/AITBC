"""Offer subscription, heartbeat, search, and WebSocket endpoints."""

from decimal import Decimal, InvalidOperation
import asyncio
import hmac
import json
import re
import secrets
import time
from typing import Any

from fastapi import APIRouter, Query, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse
import anyio
from websockets.exceptions import ConnectionClosed

from aitbc.aitbc_logging import get_logger
from aitbc.async_tasks import create_task_with_logging
from aitbc.trading.subscription_types import OfferNotification, OfferSubscription

from ..config import settings
from ..services.lease_tracker import hash_lease_token
from ..state import (
    _synced_offer_to_dict,
    get_notification_service,
    get_search_service,
    get_subscription_service,
)

router = APIRouter(tags=["subscriptions"])
logger = get_logger(__name__)

# redis is an optional dependency (lazy-imported inside the gossip/lease
# services); its error base joins the ops tuple lazily via
# _ops_error_types() (#3884) so importing redis.exceptions at module
# top does not pull the redis-py stack into every importer.

# Expected failure surface for the lease/WebSocket fallbacks below: Redis
# transport errors via the lease tracker, WebSocket send/receive failures,
# JSON/decode and data-shape errors. RuntimeError covers abort-style raises;
# genuine BaseExceptions (incl. asyncio.CancelledError and
# WebSocketDisconnect, handled separately) still propagate (#1862).
_OPS_ERRORS = (
    OSError,
    ValueError,
    InvalidOperation,
    KeyError,
    TypeError,
    AttributeError,
    RuntimeError,
    anyio.EndOfStream,
    anyio.BrokenResourceError,
    anyio.ClosedResourceError,
    ConnectionClosed,
)

_ops_error_types_cache: tuple[type[BaseException], ...] | None = None


def _ops_error_types() -> tuple[type[BaseException], ...]:
    """``_OPS_ERRORS`` plus ``redis.exceptions.RedisError`` when redis exists.

    The except-clause call is evaluated only when an exception propagates,
    and a real ``RedisError`` can only be raised by a call that already
    imported redis (the gossip/lease services lazy-import it) — resolving
    the type here keeps the redis-py stack out of this module's import
    graph (#3884). Import failure degrades to the base tuple, matching an
    environment without redis installed.
    """
    global _ops_error_types_cache
    if _ops_error_types_cache is None:
        try:
            from redis.exceptions import RedisError
        except ImportError:
            _ops_error_types_cache = _OPS_ERRORS
        else:
            _ops_error_types_cache = _OPS_ERRORS + (RedisError,)
    return _ops_error_types_cache


# #1608: offer price filters are Decimal-compared against offer prices. Bound
# them to finite, non-negative values within the same magnitude cap the
# exchange env-decimal path uses so NaN/negative/huge filters cannot reach
# the comparisons (or serialize into subscription state) unchecked.
_MAX_PRICE_FILTER = Decimal("1000000000000000")


def _price_filter(value: Any, name: str) -> Decimal | None:
    if value is None or value == "":
        return None
    try:
        bound = value if isinstance(value, Decimal) else Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError) as exc:
        raise ValueError(f"{name} must be a decimal") from exc
    if not bound.is_finite() or bound < 0 or bound > _MAX_PRICE_FILTER:
        raise ValueError(f"{name} must be a finite price between 0 and {_MAX_PRICE_FILTER}")
    return bound


def _validated_price_filters(filters: dict[str, Any]) -> tuple[Decimal | None, Decimal | None]:
    min_price = _price_filter(filters.get("min_price"), "min_price")
    max_price = _price_filter(filters.get("max_price"), "max_price")
    if min_price is not None and max_price is not None and min_price > max_price:
        raise ValueError("min_price must not exceed max_price")
    return min_price, max_price


# Active WebSocket connections per node_id. Subscription leases are keyed
# by node_id and shared by all of a node's connections, so the lease is
# revoked only when the node's last connection closes.
_ws_connections_by_node: dict[str, int] = {}

# MEM-WS-BOUNDS-1 (#3903): active offer-WS connections per client key. The
# endpoint is shared-key auth'd, so without a cap one holder could park
# unbounded sockets (each holding a lease refcount + feed slot + tasks).
_ws_connections_by_ip: dict[str, int] = {}


def _ws_client_key(websocket: WebSocket) -> str:
    """Client identity for the per-IP connection cap.

    Trading binds loopback; remote peers arrive through a trusted local
    proxy that sets X-Forwarded-For/X-Real-IP, so forwarded headers are
    honored only when the TCP peer itself is loopback (direct clients can
    spoof them otherwise).
    """
    peer = websocket.client.host if websocket.client else ""
    if peer in ("", "127.0.0.1", "::1", "localhost"):
        forwarded = websocket.headers.get("x-forwarded-for", "")
        if forwarded:
            return forwarded.split(",", 1)[0].strip()[:64] or "unknown"
        real_ip = websocket.headers.get("x-real-ip", "")
        if real_ip:
            return real_ip.strip()[:64]
    return peer or "unknown"


async def _ws_send_json(websocket: WebSocket, payload: Any) -> None:
    """send_json bounded by offer_ws_send_timeout_seconds (#3903).

    A peer that stops reading can otherwise park the heartbeat, the notify
    callback, or the handshake forever on a kernel-buffered write.
    """
    await asyncio.wait_for(websocket.send_json(payload), timeout=settings.offer_ws_send_timeout_seconds)


def _ws_message_oversize(message: str) -> bool:
    return len(message.encode("utf-8", "ignore")) > settings.offer_ws_max_message_bytes


def _ws_ip_try_acquire(client_key: str) -> bool:
    """Count one connection against the per-client cap; False when full."""
    if _ws_connections_by_ip.get(client_key, 0) >= settings.offer_ws_max_connections_per_ip:
        return False
    _ws_connections_by_ip[client_key] = _ws_connections_by_ip.get(client_key, 0) + 1
    return True


def _ws_ip_release(client_key: str) -> None:
    remaining = _ws_connections_by_ip.get(client_key, 0) - 1
    if remaining > 0:
        _ws_connections_by_ip[client_key] = remaining
    else:
        _ws_connections_by_ip.pop(client_key, None)


# #3282: active WebSocket subscribers per chain_id. Every distinct chain_id
# used to spawn an offer-sub/reconnect task pair plus a dedicated gossip
# Redis connection that survived the socket forever — unbounded task/FD/Redis
# growth for any holder of the shared TRADING_API_KEY. Sockets now carry a
# per-chain refcount and the last close stops the chain feed.
_CHAIN_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_MAX_SUBSCRIBED_CHAINS = 32
_ws_chain_subscribers: dict[str, int] = {}


def _ws_chain_id_error(chain_id: Any, sub_svc: Any) -> str | None:
    """#3282: reject unusable chain ids before any feed side effects.

    ``chain_id`` selects which offer-sub/reconnect task pair and gossip
    Redis connection to spawn, so it must be a string in the chain-id
    alphabet and the number of concurrently subscribed chains is capped.
    Returns the error message, or ``None`` when the id may proceed.
    """
    if not isinstance(chain_id, str) or not _CHAIN_ID_RE.fullmatch(chain_id):
        return "chain_id must match ^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$"
    if not sub_svc.is_chain_subscribed(chain_id) and sub_svc.subscribed_chain_count >= _MAX_SUBSCRIBED_CHAINS:
        return "too many subscribed chains"
    return None


async def _ws_chain_release(sub_svc: Any, conn: dict[str, Any]) -> None:
    """#3282: drop this socket's chain refcount; stop the feed on last leave."""
    chain_id = conn.get("chain_id")
    if chain_id is None:
        return
    remaining = _ws_chain_subscribers.get(chain_id, 0) - 1
    if remaining > 0:
        _ws_chain_subscribers[chain_id] = remaining
        return
    _ws_chain_subscribers.pop(chain_id, None)
    try:
        await sub_svc.stop_chain(chain_id)
    except _ops_error_types() as e:
        logger.debug("Chain subscription stop failed for %s: %s", chain_id, e)


# #3028: TRADING_API_KEY is a single shared service key, so node_id in the
# request body/first WS frame is self-asserted. Leases therefore carry a
# bearer token: subscribe issues a fresh ``lease_token`` (only its SHA-256
# hash is stored on the lease), and heartbeat/WebSocket subscribe for an
# already-active lease must present it. This binds lease mutation to the
# lease holder instead of to the shared key — a key holder can still open
# subscriptions for fresh node_ids (the feed is not tenant-scoped), but
# cannot squat, renew, or stream as another node's node_id.
_LEASE_TOKEN_BYTES = 32


def _new_lease_token() -> str:
    return secrets.token_urlsafe(_LEASE_TOKEN_BYTES)


def _lease_token_ok(presented: Any, stored_hash: str) -> bool:
    """Constant-time check of a presented bearer token against the stored hash."""
    return isinstance(presented, str) and bool(presented) and hmac.compare_digest(hash_lease_token(presented), stored_hash)


async def _lease_token_state_or_503(svc: Any, node_id: str) -> tuple[bool, str | None] | JSONResponse:
    """Read ``(active, token_hash)`` for ``node_id``, failing closed."""
    try:
        return await svc.lease_token_state(node_id)
    except _ops_error_types() as e:
        logger.warning("Lease token state read failed for %s: %s", node_id, e)
        return JSONResponse(status_code=503, content={"error": "lease store unavailable"})


@router.post("/v1/trading/offers/subscribe")
async def subscribe_to_offers(request: dict[str, Any]):
    """Register an offer subscription and obtain a lease.

    Mirrors the blockchain-node ``POST /rpc/subscribe`` pattern.
    Returns a lease expiry timestamp that the client uses to track
    when to renew via the heartbeat endpoint.

    v0.10.1 §B19: Uses the Redis-backed :class:`OfferLeaseTracker` for
    real lease management.  Falls back to a computed expiry when Redis
    is unavailable so the endpoint always returns a valid response.
    """
    node_id = request.get("node_id", "")
    chain_id = request.get("chain_id", settings.default_chain_id)
    if not node_id:
        return JSONResponse(status_code=400, content={"error": "node_id is required"})

    svc = get_subscription_service()
    lease_duration = settings.offer_subscription_heartbeat_seconds * 3
    state = await _lease_token_state_or_503(svc, node_id)
    if isinstance(state, JSONResponse):
        return state
    active, stored_hash = state
    presented_token = request.get("lease_token")
    lease_token_out: str | None = None
    if active:
        # An active lease may only be renewed by its bearer-token holder.
        # Leases issued before token binding (stored_hash None) are refused
        # until they expire and are re-issued — the window is one lease TTL.
        if stored_hash is None or not _lease_token_ok(presented_token, stored_hash):
            return JSONResponse(
                status_code=403,
                content={"error": "lease_token missing or does not match the active lease for node_id"},
            )
        try:
            expiry = await svc.renew_lease(node_id=node_id)
            if expiry == 0.0:
                # Lease vanished between the check and the renewal.
                lease_token_out = _new_lease_token()
                expiry = await svc.register_lease(node_id=node_id, chain_id=chain_id, lease_token=lease_token_out)
        except _ops_error_types() as e:
            logger.warning("Lease renewal failed for %s: %s — using computed expiry", node_id, e)
            expiry = time.time() + lease_duration
    else:
        lease_token_out = _new_lease_token()
        try:
            expiry = await svc.register_lease(node_id=node_id, chain_id=chain_id, lease_token=lease_token_out)
        except _ops_error_types() as e:
            logger.warning("Lease registration failed for %s: %s — using computed expiry", node_id, e)
            expiry = time.time() + lease_duration
    return {
        "node_id": node_id,
        "chain_id": chain_id,
        "expiry": expiry,
        "lease_duration": lease_duration,
        # Plaintext token is returned only when a new lease was issued;
        # it is null on renewal so the stored binding cannot be rotated
        # by re-subscribing with the same token.
        "lease_token": lease_token_out,
    }


@router.post("/v1/trading/offers/heartbeat")
async def offer_heartbeat(request: dict[str, Any]):
    """Renew an offer subscription lease.

    Mirrors the blockchain-node ``POST /rpc/heartbeat`` pattern.

    v0.10.1 §B19: Uses the Redis-backed :class:`OfferLeaseTracker` to
    renew the lease.  Falls back to a computed expiry when Redis is
    unavailable or the lease was not found.
    """
    node_id = request.get("node_id", "")
    chain_id = request.get("chain_id", settings.default_chain_id)
    if not node_id:
        return JSONResponse(status_code=400, content={"error": "node_id is required"})

    svc = get_subscription_service()
    lease_duration = settings.offer_subscription_heartbeat_seconds * 3
    state = await _lease_token_state_or_503(svc, node_id)
    if isinstance(state, JSONResponse):
        return state
    active, stored_hash = state
    presented_token = request.get("lease_token")
    lease_token_out: str | None = None
    if active:
        # #3028: renewing someone else's lease requires its bearer token.
        if stored_hash is None or not _lease_token_ok(presented_token, stored_hash):
            return JSONResponse(
                status_code=403,
                content={"error": "lease_token missing or does not match the active lease for node_id"},
            )
        try:
            expiry = await svc.renew_lease(node_id=node_id)
            if expiry == 0.0:
                # Lease vanished between the check and the renewal.
                lease_token_out = _new_lease_token()
                expiry = await svc.register_lease(node_id=node_id, chain_id=chain_id, lease_token=lease_token_out)
        except _ops_error_types() as e:
            logger.warning("Lease renewal failed for %s: %s — using computed expiry", node_id, e)
            expiry = time.time() + lease_duration
    else:
        # No active lease — issue a fresh bound lease (same as subscribe).
        lease_token_out = _new_lease_token()
        try:
            expiry = await svc.register_lease(node_id=node_id, chain_id=chain_id, lease_token=lease_token_out)
        except _ops_error_types() as e:
            logger.warning("Lease registration failed for %s: %s — using computed expiry", node_id, e)
            expiry = time.time() + lease_duration
    return {
        "node_id": node_id,
        "chain_id": chain_id,
        "expiry": expiry,
        "renewed": True,
        "lease_token": lease_token_out,
    }


async def _offer_ws_lease_gate(
    websocket: WebSocket, sub_svc: Any, node_id: str, presented_token: Any
) -> tuple[bool, str | None] | None:
    """#3028 lease-token gate for the WS handshake.

    Returns ``(active, stored_hash)`` when the socket may proceed, or
    ``None`` after sending an error + close. Runs before any subscriber
    refcount/lease side effects — a rejected socket must not decrement a
    sibling's count or revoke the real holder's lease in the caller's
    ``finally`` block.
    """
    try:
        active, stored_hash = await sub_svc.lease_token_state(node_id)
    except _ops_error_types() as e:
        logger.warning("WebSocket lease token check failed for %s: %s", node_id, e)
        await _ws_send_json(websocket, {"error": "lease store unavailable"})
        # 1013 try-again-later: the store may recover; the client can retry.
        await websocket.close(code=1013)
        return None
    if active and (stored_hash is None or not _lease_token_ok(presented_token, stored_hash)):
        await _ws_send_json(websocket, {"error": "lease_token missing or does not match the active lease for node_id"})
        await websocket.close(code=1008)
        return None
    return active, stored_hash


async def _offer_ws_lease_ensure(sub_svc: Any, node_id: str, chain_id: str, active: bool) -> tuple[float, str | None]:
    """Renew an existing bound lease or issue a fresh one for ``node_id``.

    Returns ``(lease_expiry, lease_token_out)``; the plaintext token is
    only non-None when this socket issued the lease (fresh node_id or a
    lease that vanished mid-handshake).
    """
    lease_expiry: float = 0.0
    lease_token_out: str | None = None
    try:
        if active:
            lease_expiry = await sub_svc.renew_lease(node_id=node_id)
            if lease_expiry == 0.0:
                # Lease vanished between the gate and the renewal.
                lease_token_out = _new_lease_token()
                lease_expiry = await sub_svc.register_lease(node_id=node_id, chain_id=chain_id, lease_token=lease_token_out)
        else:
            lease_token_out = _new_lease_token()
            lease_expiry = await sub_svc.register_lease(node_id=node_id, chain_id=chain_id, lease_token=lease_token_out)
    except _ops_error_types() as e:
        logger.warning("WebSocket lease registration failed for %s: %s", node_id, e)
    return lease_expiry, lease_token_out


async def _offer_ws_read_config(websocket: WebSocket, conn: dict[str, Any]) -> dict[str, Any] | None:
    """Bounded receive + parse of the handshake config frame (#3903).

    Returns the decoded dict, or None after sending an error + close when
    the frame is late, oversized, or not JSON.
    """
    try:
        message = await asyncio.wait_for(websocket.receive_text(), timeout=settings.offer_ws_receive_timeout_seconds)
    except TimeoutError:
        await websocket.close(code=1001)
        return None
    if _ws_message_oversize(message):
        await _ws_send_json(websocket, {"error": "message too large"})
        await websocket.close(code=1009)
        return None
    try:
        data = json.loads(message)
    except json.JSONDecodeError:
        await _ws_send_json(websocket, {"error": "Invalid JSON"})
        await websocket.close(code=1008)
        return None
    conn["last_rx"] = time.time()
    return data


async def _offer_ws_setup(
    websocket: WebSocket,
    sub_svc: Any,
    notif_svc: Any,
    conn: dict[str, Any],
) -> bool:
    """Handshake phase of the offer WebSocket: receive config, validate,
    register lease/subscriber, start the chain feed and ack. Returns False
    after sending an error + close when the config is unusable. Progress is
    reported through ``conn`` so the caller's ``finally`` can clean up a
    partially-registered connection exactly as the inline version did."""
    data = await _offer_ws_read_config(websocket, conn)
    if data is None:
        return False

    node_id = data.get("node_id", "")
    chain_id = data.get("chain_id", settings.default_chain_id)
    filters = data.get("filters", {})
    conn["node_id"] = node_id

    if not node_id:
        await _ws_send_json(websocket, {"error": "node_id is required"})
        await websocket.close(code=1008)
        return False
    chain_error = _ws_chain_id_error(chain_id, sub_svc)
    if chain_error is not None:
        await _ws_send_json(websocket, {"error": chain_error})
        await websocket.close(code=1008)
        return False
    if not isinstance(filters, dict):
        await _ws_send_json(websocket, {"error": "filters must be an object"})
        await websocket.close(code=1008)
        return False
    try:
        min_price, max_price = _validated_price_filters(filters)
    except ValueError as exc:
        await _ws_send_json(websocket, {"error": str(exc)})
        await websocket.close(code=1008)
        return False

    # #3028: node_id is self-asserted on a shared service key, so an
    # already-active lease may only be driven by its bearer-token holder.
    gate = await _offer_ws_lease_gate(websocket, sub_svc, node_id, data.get("lease_token"))
    if gate is None:
        return False
    active, _stored_hash = gate

    # Unique per connection: two sockets from the same node must not
    # overwrite each other's notification registration.
    subscriber_id = f"{node_id}:{chain_id}:{secrets.token_hex(4)}"
    conn["subscriber_id"] = subscriber_id
    _ws_connections_by_node[node_id] = _ws_connections_by_node.get(node_id, 0) + 1

    # v0.10.1 §B19: Register/renew a lease for this subscriber. A fresh
    # node_id gets a newly-issued bearer token returned in the ack; an
    # existing lease is only renewed (its token binding is unchanged).
    lease_expiry, lease_token_out = await _offer_ws_lease_ensure(sub_svc, node_id, chain_id, active)

    # Build subscription from filters
    subscription = OfferSubscription(
        chain_id=filters.get("chain_id", chain_id),
        service_type=filters.get("service_type"),
        min_price=min_price,
        max_price=max_price,
        region=filters.get("region"),
        gpu_model=filters.get("gpu_model"),
        debounce_ms=settings.offer_subscription_debounce_ms,
    )

    # Notification callback — sends batch to this WebSocket
    async def _notify(notification: OfferNotification) -> None:
        try:
            await _ws_send_json(websocket, notification.to_dict())
        except _ops_error_types() as e:
            logger.debug("Notification send failed for %s: %s", subscriber_id, e)

    await notif_svc.register_subscriber(subscriber_id, subscription, _notify)

    # #3282: count this socket against the chain feed; the endpoint's
    # finally decrements and stops the chain when the last socket leaves.
    _ws_chain_subscribers[chain_id] = _ws_chain_subscribers.get(chain_id, 0) + 1
    conn["chain_id"] = chain_id

    # Start chain subscription if not already running
    await sub_svc.start_chain(chain_id)

    await _ws_send_json(
        websocket,
        {
            "status": "subscribed",
            "node_id": node_id,
            "chain_id": chain_id,
            "filters": filters,
            "lease_expiry": lease_expiry,
            # Plaintext bearer token only when this socket issued the
            # lease; null when it joined an existing bound lease.
            "lease_token": lease_token_out,
        },
    )
    return True


async def _offer_ws_heartbeat(
    websocket: WebSocket, sub_svc: Any, node_id: str, subscriber_id: str, conn: dict[str, Any]
) -> None:
    """Ping the socket every heartbeat interval and renew the node lease.

    MEM-WS-BOUNDS-1 (#3903): the lease is only renewed while the client is
    demonstrably alive — ``conn["last_rx"]`` is stamped on every inbound
    frame, so a silent peer stops being renewed and the socket is closed
    instead of holding the lease + feed slot forever.
    """
    try:
        while True:
            await asyncio.sleep(settings.offer_subscription_heartbeat_seconds)
            last_rx = conn.get("last_rx", 0.0)
            if time.time() - last_rx > settings.offer_ws_receive_timeout_seconds:
                logger.info("Offer WS client %s silent past liveness window — closing", subscriber_id)
                try:
                    await websocket.close(code=1001)
                except _ops_error_types():
                    pass
                return
            # v0.10.1 §B19: Renew lease on each heartbeat
            try:
                await sub_svc.renew_lease(node_id=node_id)
            except _ops_error_types() as e:
                logger.debug("Lease renewal failed for %s: %s", node_id, e)
            await _ws_send_json(websocket, {"type": "ping", "timestamp": time.time()})
    except WebSocketDisconnect:
        pass
    except _ops_error_types() as e:
        logger.debug("Offer heartbeat task ended for %s: %s", subscriber_id, e)


async def _offer_ws_receive(
    websocket: WebSocket, sub_svc: Any, node_id: str, subscriber_id: str, conn: dict[str, Any]
) -> None:
    """Read client frames; a ``pong`` triggers lease validation and an
    expired lease closes the socket.

    MEM-WS-BOUNDS-1 (#3903): receive_text is bounded by
    ``offer_ws_receive_timeout_seconds`` — the client must send *something*
    (the protocol expects a pong per ping) inside the window or the task
    exits and the endpoint's finally releases the lease/feed slot. Every
    frame also refreshes ``conn["last_rx"]`` for the heartbeat's liveness
    gate, and oversized frames close the socket.
    """
    try:
        while True:
            msg = await _offer_ws_next_frame(websocket, subscriber_id)
            if msg is None:
                return
            conn["last_rx"] = time.time()
            try:
                parsed = json.loads(msg)
            except json.JSONDecodeError:
                continue
            if parsed.get("type") == "pong" and not await _offer_ws_pong(websocket, sub_svc, node_id):
                return
    except WebSocketDisconnect:
        pass
    except _ops_error_types() as e:
        logger.debug("Offer receive task ended for %s: %s", subscriber_id, e)


async def _offer_ws_next_frame(websocket: WebSocket, subscriber_id: str) -> str | None:
    """One bounded receive_text; None after timeout/oversize close (#3903)."""
    try:
        msg = await asyncio.wait_for(websocket.receive_text(), timeout=settings.offer_ws_receive_timeout_seconds)
    except TimeoutError:
        logger.info("Offer WS client %s exceeded receive timeout — closing", subscriber_id)
        try:
            await websocket.close(code=1001)
        except _ops_error_types():
            pass
        return None
    if _ws_message_oversize(msg):
        await _ws_send_json(websocket, {"error": "message too large"})
        await websocket.close(code=1009)
        return None
    return msg


async def _offer_ws_pong(websocket: WebSocket, sub_svc: Any, node_id: str) -> bool:
    """Lease validation on a client pong; False means the socket was closed."""
    # v0.10.1 §B19: Validate lease on WebSocket receive
    try:
        valid = await sub_svc.validate_lease(node_id=node_id)
        if not valid:
            logger.info("Lease invalid for %s — closing WebSocket", node_id)
            await _ws_send_json(websocket, {"error": "lease expired"})
            await websocket.close(code=1008)
            return False
    except _ops_error_types() as e:
        # Tolerate lease-check errors; the lease TTL still bounds a dead subscription.
        logger.debug("Lease validation failed for %s: %s", node_id, e)
    return True


async def _offer_ws_run(websocket: WebSocket, sub_svc: Any, node_id: str, subscriber_id: str, conn: dict[str, Any]) -> None:
    """Run the heartbeat + receive tasks until the first completes, then
    cancel the survivor."""
    heartbeat_task = create_task_with_logging(
        _offer_ws_heartbeat(websocket, sub_svc, node_id, subscriber_id, conn), name="trading_offer_heartbeat"
    )
    receive_task = create_task_with_logging(
        _offer_ws_receive(websocket, sub_svc, node_id, subscriber_id, conn), name="trading_offer_receive"
    )
    done, pending = await asyncio.wait([heartbeat_task, receive_task], return_when=asyncio.FIRST_COMPLETED)
    for task in pending:
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass


@router.websocket("/v1/trading/offers/subscribe/ws")
async def offer_subscription_websocket(websocket: WebSocket):
    """WebSocket endpoint for real-time offer change streaming.

    Protocol:
    1. Client connects and sends first message with filters:
       {"node_id": "...", "chain_id": "...", "filters": {...}}
    2. Server registers the subscriber and starts streaming offer events
    3. Server sends ping every 20s to keep connection alive
    4. Events are debounced into batches via OfferNotificationService
    """
    await websocket.accept()
    conn: dict[str, Any] = {"node_id": "", "subscriber_id": None, "last_rx": time.time()}
    client_key = _ws_client_key(websocket)
    # MEM-WS-BOUNDS-1 (#3903): per-client connection cap — counted here so a
    # refused socket never reaches lease/feed side effects.
    if not _ws_ip_try_acquire(client_key):
        await _ws_send_json(websocket, {"error": "too many connections"})
        await websocket.close(code=1013)
        return
    sub_svc = get_subscription_service()
    notif_svc = get_notification_service()

    try:
        if not await _offer_ws_setup(websocket, sub_svc, notif_svc, conn):
            return
        await _offer_ws_run(websocket, sub_svc, conn["node_id"], conn["subscriber_id"], conn)

    except WebSocketDisconnect:
        logger.info("Offer WebSocket subscriber disconnected: %s", conn["subscriber_id"])
    except _ops_error_types() as e:
        logger.error("Offer WebSocket error for %s: %s", conn["subscriber_id"], e)
    finally:
        _ws_ip_release(client_key)
        subscriber_id = conn["subscriber_id"]
        node_id = conn["node_id"]
        if subscriber_id:
            # Use the bound node_id, not a re-parse of subscriber_id: a
            # node_id containing ':' would decrement/revoke a different
            # node's refcount (subscriber_id embeds chain_id and a token).
            try:
                await notif_svc.unregister_subscriber(subscriber_id)
            except _ops_error_types() as e:
                logger.debug("Unregistering subscriber %s failed: %s", subscriber_id, e)
            # v0.10.1 §B19: Revoke the node's lease only when its last
            # WebSocket connection closes — sibling connections share it.
            remaining = _ws_connections_by_node.get(node_id, 0) - 1
            if remaining > 0:
                _ws_connections_by_node[node_id] = remaining
            else:
                _ws_connections_by_node.pop(node_id, None)
                try:
                    await sub_svc.revoke_lease(node_id)
                except _ops_error_types() as e:
                    logger.debug("Lease revocation failed for %s: %s", node_id, e)
        # #3282: last socket off a chain stops its feed — no immortal
        # offer-sub/reconnect tasks or gossip Redis connections.
        await _ws_chain_release(sub_svc, conn)
        try:
            await websocket.close()
        except _ops_error_types() as e:
            logger.debug("WebSocket close failed for %s: %s", subscriber_id, e)


@router.get("/v1/trading/offers/subscription-status")
def get_subscription_status():
    """Get per-chain subscription health status.

    Returns: chain_id, status (subscribed/reconnecting/polling_fallback),
    last_event, event_count for each chain with an active subscription.
    """
    svc = get_subscription_service()
    return svc.get_chain_status()


@router.get("/v1/trading/offers/search")
def search_offers(
    q: str = "",
    chain_id: str | None = None,
    service_type: str | None = None,
    min_price: Decimal | None = None,
    max_price: Decimal | None = None,
    limit: int = Query(100, ge=1, le=500),
):
    """Search offers via the optional search index (B7).

    Falls back to in-memory search when the external index is unavailable.
    """
    # #1608: price bounds must be finite, non-negative, bounded, and ordered —
    # NaN/negative/huge/inverted filters are client errors, not 500s.
    try:
        min_price = _price_filter(min_price, "min_price")
        max_price = _price_filter(max_price, "max_price")
        if min_price is not None and max_price is not None and min_price > max_price:
            raise ValueError("min_price must not exceed max_price")
    except ValueError as exc:
        return JSONResponse(status_code=400, content={"error": str(exc)})
    svc = get_search_service()
    results = svc.search(
        query=q,
        chain_id=chain_id,
        service_type=service_type,
        min_price=min_price,
        max_price=max_price,
        limit=limit,
    )
    return [_synced_offer_to_dict(o) for o in results]
