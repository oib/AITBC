"""Subscription RPC endpoints for lease-based block push system."""

import re
from typing import Any

from fastapi import HTTPException

from ..config import settings
from ..lease_tracker import lease_tracker
from ..logger import get_logger

logger = get_logger(__name__)

# #3122: chain_id is written into Redis lease keys/hashes — an unvalidated
# value lets an anonymously-mintable key grow arbitrary key namespaces.
# Charset mirrors the ops-side convention and excludes the "|" member
# separator used by composite lease members.
_CHAIN_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")


def _validated_chain_id(value: Any) -> str:
    """Return ``value`` as a bounded chain id or raise 400."""
    chain_id = str(value)
    if not _CHAIN_ID_RE.match(chain_id):
        raise HTTPException(
            status_code=400,
            detail="chain_id must match ^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$",
        )
    return chain_id


def _bounded_lease_duration(duration: Any) -> int | None:
    """Validate and bound a client-requested lease duration (#1703).

    Returns the duration in whole seconds, or None when the caller omitted it
    (the settings default applies). Non-numeric values are rejected with 400
    instead of surfacing as a 500 inside ``time.time() + duration``; values
    above ``settings.subscription_max_lease_duration`` are clamped so a lease
    can never be pinned effectively forever.
    """
    if duration is None:
        return None
    if isinstance(duration, bool) or not isinstance(duration, int | float):
        raise HTTPException(status_code=400, detail="duration must be a number of seconds")
    if duration <= 0:
        raise HTTPException(status_code=400, detail="duration must be positive")
    max_duration = settings.subscription_max_lease_duration
    if duration > max_duration:
        logger.warning("Clamping requested lease duration %s to maximum %s", duration, max_duration)
        return max_duration
    return int(duration)


async def register_subscription(request: dict[str, Any]) -> dict[str, Any]:
    """Register a follower node for block subscription with a lease.

    Request body:
        node_id: str - Unique identifier for the follower node
        transport: str - Transport method (websocket, http, redis)
        chain_id: str - Chain ID to subscribe to
        duration: int (optional) - Lease duration in seconds
        _client_ip: str (injected by router) - IP of the subscribing node

    Returns:
        node_id: str
        transport: str
        chain_id: str
        expiry: float - Unix timestamp when lease expires
        lease_duration: int - Actual lease duration granted
    """
    node_id = request.get("node_id")
    transport = request.get("transport", "websocket")
    chain_id = _validated_chain_id(request.get("chain_id") or settings.chain_id)
    duration = _bounded_lease_duration(request.get("duration"))
    client_ip = request.get("_client_ip", "unknown")
    if not node_id:
        raise HTTPException(status_code=400, detail="node_id is required")
    if transport not in ["websocket", "http", "redis"]:
        raise HTTPException(status_code=400, detail=f"Invalid transport: {transport}")
    logger.info(
        "Subscription request from node_id=%s (ip=%s), lease_tracker._running=%s", node_id, client_ip, lease_tracker._running
    )
    try:
        expiry = await lease_tracker.register_subscriber(
            node_id=node_id, transport=transport, chain_id=chain_id, duration=duration, client_ip=client_ip
        )
        return {
            "node_id": node_id,
            "transport": transport,
            "chain_id": chain_id,
            "expiry": expiry,
            "lease_duration": duration or settings.lease_duration,
        }
    except Exception as e:
        logger.error("Failed to register subscription: %s", e)
        logger.exception("Unhandled exception")

        raise HTTPException(status_code=500, detail="Internal server error") from e


async def heartbeat(request: dict[str, Any]) -> dict[str, Any]:
    """Extend a subscriber's lease via heartbeat.

    Request body:
        node_id: str - Subscriber node ID
        chain_id: str (optional) - Extend only this chain's lease; omitted
            means extend every lease the node holds
        duration: int (optional) - Additional duration in seconds
        _client_ip: str (injected by router) - IP of the heartbeat sender

    Returns:
        node_id: str
        expiry: float - New expiry timestamp
        lease_duration: int - Duration added
    """
    node_id = request.get("node_id")
    raw_chain_id = request.get("chain_id")
    chain_id = _validated_chain_id(raw_chain_id) if raw_chain_id is not None else None
    duration = _bounded_lease_duration(request.get("duration"))
    client_ip = request.get("_client_ip", "unknown")
    if not node_id:
        raise HTTPException(status_code=400, detail="node_id is required")
    try:
        expiry = await lease_tracker.extend_lease(node_id, duration, client_ip=client_ip, chain_id=chain_id)
        if expiry == 0.0:
            raise HTTPException(status_code=404, detail="Subscriber not found or lease expired")
        return {"node_id": node_id, "expiry": expiry, "lease_duration": duration or settings.lease_duration}
    except HTTPException:
        raise
    except Exception as e:
        logger.error("Failed to extend lease: %s", e)
        logger.exception("Unhandled exception")

        raise HTTPException(status_code=500, detail="Internal server error") from e


async def get_lease_status(node_id: str) -> dict[str, Any]:
    """Check the lease status for a subscriber.

    Returns:
        node_id: str
        expiry: float - Expiry timestamp (0 if not found/expired)
        valid: bool - Whether lease is currently valid
        remaining_seconds: int - Seconds until expiry (0 if invalid)
    """
    try:
        import time

        expiry = await lease_tracker.get_lease_expiry(node_id)
        now = time.time()
        valid = expiry > now
        remaining = int(expiry - now) if valid else 0
        return {"node_id": node_id, "expiry": expiry, "valid": valid, "remaining_seconds": remaining}
    except Exception as e:
        logger.error("Failed to get lease status: %s", e)
        logger.exception("Unhandled exception")

        raise HTTPException(status_code=500, detail="Internal server error") from e


async def revoke_subscription(node_id: str) -> dict[str, Any]:
    """Revoke a subscriber's lease.

    Returns:
        node_id: str
        revoked: bool - Whether lease was revoked
    """
    try:
        revoked = await lease_tracker.revoke_lease(node_id)
        return {"node_id": node_id, "revoked": revoked}
    except Exception as e:
        logger.error("Failed to revoke lease: %s", e)
        logger.exception("Unhandled exception")

        raise HTTPException(status_code=500, detail="Internal server error") from e


async def get_subscribers(chain_id: str | None = None, node_id: str | None = None) -> dict[str, Any]:
    """Get all subscribers with valid leases.

    Query params:
        chain_id: str (optional) - Filter by chain ID
        node_id: str (optional) - Restrict to one node's leases (#1966/#1981:
            issued join keys are scoped to their own node_id by the router)

    Returns:
        subscribers: list - List of subscriber info
        count: int - Number of valid subscribers
    """
    try:
        subscribers = await lease_tracker.get_valid_subscribers(chain_id)
        if node_id is not None:
            subscribers = [s for s in subscribers if s.node_id == node_id]
        return {
            "subscribers": [
                {
                    "node_id": s.node_id,
                    "transport": s.transport,
                    "chain_id": s.chain_id,
                    "expiry": s.expiry,
                    "client_ip": s.client_ip,
                }
                for s in subscribers
            ],
            "count": len(subscribers),
        }
    except Exception as e:
        logger.error("Failed to get subscribers: %s", e)
        logger.exception("Unhandled exception")

        raise HTTPException(status_code=500, detail="Internal server error") from e
