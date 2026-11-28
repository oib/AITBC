"""
Subscription router.
"""

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request, status

from aitbc.rate_limiting import rate_limit

from .. import peer_keys
from ..escrow_routes import rpc_fleet_key_accepted, verify_rpc_peer_key
from ..subscription import (
    get_lease_status,
    get_subscribers,
    heartbeat,
    register_subscription,
    revoke_subscription,
)

router = APIRouter(tags=["subscription"])


def _join_public_base_url() -> str:
    """Public base URL advertised in the join response (#1875 F7).

    Built from operator configuration only — ``AITBC_PROTOCOL`` /
    ``AITBC_HOSTNAME``, then the node's FQDN — never from request headers:
    ``/rpc/join`` is reachable through nginx, and reflecting client-supplied
    ``X-Forwarded-*``/``Host`` would let any caller mint a response whose
    bootstrap/subscribe URLs point at an attacker host. This mirrors the
    ``/network-info`` resolution in ``routers/core.py``.
    """
    import os
    import socket

    protocol = (os.getenv("AITBC_PROTOCOL") or "https").lower()
    if protocol not in ("http", "https"):
        protocol = "https"
    hostname = os.getenv("AITBC_HOSTNAME") or socket.getfqdn() or socket.gethostname()
    hostname = hostname.split(":")[0]
    return f"{protocol}://{hostname}"


def _enforce_key_node_binding(api_key: str, node_id: str) -> None:
    """Issued join keys may only manage their own node_id's lease.

    Keys from ``BLOCKCHAIN_RPC_API_KEY_PEERS`` are fleet-internal and
    unbound. Any other authenticated key must resolve to an ACTIVE issued
    scope — classify once via ``peer_key_node_scope`` and fail closed on
    ``None``. Re-checking ``is_issued_key`` here was a TOCTOU (#1994): a
    key revoked between ``verify_rpc_peer_key`` and this check read as
    "not issued" and skipped the binding entirely, acting as an unbound
    fleet key.
    """
    if rpc_fleet_key_accepted(api_key):
        return
    scope = peer_keys.peer_key_node_scope(api_key)
    if scope is None:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Peer key has no active node scope",
        )
    if scope != node_id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Issued peer key is bound to a different node_id",
        )


@router.post("/join", summary="Self-serve island join: issue a node-bound peer key")
@rate_limit(rate=5, per=3600, error_message="Join rate limit exceeded — try again later")
def join_route(request: Request, body: dict[str, Any]) -> dict[str, Any]:
    """Issue a peer key bound to the caller's node_id.

    The key is returned once and only its hash is stored; it authorizes
    /rpc/subscribe, /rpc/heartbeat and /rpc/lease/{node_id} for that node_id
    only. Chain config files are served separately at /agent/bootstrap.env
    and /agent/genesis.json.
    """
    client_ip = request.client.host if request.client else "unknown"
    node_id = str(body.get("node_id") or "").strip()
    contact = str(body.get("contact") or "").strip() or None

    # #3122: contact is persisted verbatim in peer_keys — cap it so a
    # self-serve join cannot store multi-MB rows (body cap is 10 MiB).
    if contact is not None and len(contact) > peer_keys.MAX_CONTACT_LENGTH:
        # Literal message (not an f-string): the OpenAPI drift extractor
        # keeps f-string placeholders verbatim, which would publish
        # "{peer_keys.MAX_CONTACT_LENGTH}" to clients. Keep in sync with
        # peer_keys.MAX_CONTACT_LENGTH.
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="contact must be at most 256 characters",
        )
    if not peer_keys.valid_node_id(node_id):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="node_id must match ^[a-zA-Z0-9][a-zA-Z0-9._-]{2,63}$",
        )
    if peer_keys.node_id_taken(node_id):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="node_id already enrolled — contact the operator to re-issue",
        )
    if peer_keys.recent_count_for_ip(client_ip) >= peer_keys.MAX_KEYS_PER_IP_PER_DAY:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Too many keys issued for this address today",
        )
    if peer_keys.total_count() >= peer_keys.MAX_TOTAL_KEYS:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Island join capacity reached — contact the operator",
        )

    key = peer_keys.issue(node_id, client_ip, contact)

    base_url = _join_public_base_url()
    return {
        "node_id": node_id,
        "peer_key": key,
        "env_snippet": f"BLOCKCHAIN_RPC_API_KEY={key}",
        "bootstrap_env_url": f"{base_url}/agent/bootstrap.env",
        "genesis_json_url": f"{base_url}/agent/genesis.json",
        "subscribe_url": f"{base_url}/rpc/subscribe",
        "note": "The peer key is shown once and bound to this node_id; store it in the node's env.",
    }


@router.post("/subscribe", summary="Register for block subscription with lease")
@rate_limit(rate=10, per=60)
async def register_subscription_route(
    request: Request, body: dict[str, Any], api_key: str = Depends(verify_rpc_peer_key)
) -> dict[str, Any]:
    """Register a follower node for block subscription with a lease"""
    client_ip = request.client.host if request.client else "unknown"
    body["_client_ip"] = client_ip
    _enforce_key_node_binding(api_key, str(body.get("node_id") or ""))
    return await register_subscription(body)


@router.post("/heartbeat", summary="Extend subscription lease via heartbeat")
@rate_limit(rate=60, per=60)
async def heartbeat_route(
    request: Request, body: dict[str, Any], api_key: str = Depends(verify_rpc_peer_key)
) -> dict[str, Any]:
    """Extend a subscriber's lease via heartbeat"""
    client_ip = request.client.host if request.client else "unknown"
    body["_client_ip"] = client_ip
    _enforce_key_node_binding(api_key, str(body.get("node_id") or ""))
    return await heartbeat(body)


@router.get("/lease/{node_id}", summary="Get lease status for a subscriber")
@rate_limit(rate=100, per=60)
async def lease_status_route(
    request: Request,  # noqa: ARG001
    node_id: str,
    api_key: str = Depends(verify_rpc_peer_key),
) -> dict[str, Any]:
    """Check the lease status for a subscriber.

    Peer-key gated (#1936): lease state is node-local subscription
    bookkeeping — the live follower topology of this hub — not chain
    data, so it does not belong on the public read surface. The read
    takes the same credential as the other lease routes, with the same
    issued-key node_id binding.
    """
    _enforce_key_node_binding(api_key, node_id)
    return await get_lease_status(node_id)


@router.delete("/lease/{node_id}", summary="Revoke subscription lease")
@rate_limit(rate=10, per=60)
async def revoke_lease_route(request: Request, node_id: str, api_key: str = Depends(verify_rpc_peer_key)) -> dict[str, Any]:  # noqa: ARG001
    """Revoke a subscriber's lease"""
    _enforce_key_node_binding(api_key, node_id)
    return await revoke_subscription(node_id)


@router.get("/subscribers", summary="Get all valid subscribers")
@rate_limit(rate=100, per=60)
async def subscribers_route(
    request: Request,  # noqa: ARG001
    chain_id: str | None = None,
    api_key: str = Depends(verify_rpc_peer_key),  # noqa: ARG001
) -> dict[str, Any]:
    """Get all subscribers with valid leases.

    Peer-key gated (#1936): the subscriber list is node-local lease
    state (which fleet nodes hold live leases), not chain data — it
    stays off the public read surface like the rest of the lease API.

    Issued join keys are scoped to their own node_id (#1966/#1981): they
    see only their own valid subscriber rows. Fleet/admin keys keep the
    full list. A missing or revoked scope fails closed with 403 — never
    an unfiltered fallback.
    """
    if rpc_fleet_key_accepted(api_key):
        return await get_subscribers(chain_id)
    scope = peer_keys.peer_key_node_scope(api_key)
    if scope is None:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Peer key has no active node scope",
        )
    return await get_subscribers(chain_id, node_id=scope)
