"""
Island-related RPC endpoints.
"""

import json
import os
import socket
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from fastapi import HTTPException, Request
from pydantic import BaseModel

from aitbc.constants import DATA_DIR, KEYSTORE_DIR

from ..config import settings
from ..logger import get_logger
from ..network.island_manager import get_island_manager

_logger = get_logger(__name__)


class JoinIslandRequest(BaseModel):
    """Request model for joining an island"""

    island_id: str
    island_name: str
    chain_id: str | list[str]
    role: str = "compute-provider"
    is_hub: bool = False


class JoinIslandResponse(BaseModel):
    """Response model for joining an island"""

    success: bool
    island_id: str
    island_name: str
    island_chain_id: str
    status: str
    message: str
    credentials: dict[str, Any]
    members: list[dict[str, Any]]


class LeaveIslandRequest(BaseModel):
    """Request model for leaving an island"""

    island_id: str


class LeaveIslandResponse(BaseModel):
    """Response model for leaving an island"""

    success: bool
    island_id: str
    status: str
    message: str
    code: str


class BridgeRequestRequest(BaseModel):
    """Request model for requesting a bridge"""

    target_island_id: str


class BridgeRequestResponse(BaseModel):
    """Response model for bridge request"""

    success: bool
    request_id: str
    target_island_id: str
    status: str
    message: str


def _hub_advertised_host() -> str:
    """Hostname remote nodes can resolve for this hub.

    F-5d: prefer explicit operator overrides before socket.gethostname(),
    which may return a hostname that is not resolvable from remote nodes.
    """
    return os.getenv("AITBC_HOSTNAME") or settings.hub_discovery_url or socket.gethostname()


def _advertised_rpc_url(hub_host: str, public_scheme: str) -> str:
    """``<scheme>://<host>/rpc`` without double-scheming (#4619).

    ``AITBC_HOSTNAME``/``hub_discovery_url`` may carry a scheme
    (``HUB_DISCOVERY_URL=http://10.103.5.113`` on http-only meshes); prefixing
    ``public_scheme://`` onto that produced ``https://http://host/rpc`` and
    every exchange-island call then dialed ``host='http'``. A scheme-ful value
    is operator configuration like AITBC_PROTOCOL, so its own scheme wins; a
    bare host keeps the AITBC_PROTOCOL/default-https behaviour. Any path on
    the configured URL is preserved ahead of ``/rpc``.
    """
    host = hub_host.strip()
    candidate = host if "://" in host else f"{public_scheme}://{host}"
    parts = urlsplit(candidate)
    scheme = parts.scheme.lower() if parts.scheme in ("http", "https") else public_scheme
    base = urlunsplit((scheme, parts.netloc, parts.path.rstrip("/"), "", ""))
    return f"{base}/rpc"


def _build_join_credentials(island_id: str, island_name: str, island_chain_id: str) -> dict[str, Any]:
    """Build the credentials block returned to a joining node."""
    hub_host = _hub_advertised_host()
    if hub_host == socket.gethostname():
        _logger.warning(
            "Join credentials using socket.gethostname() %s — set AITBC_HOSTNAME "
            "or hub_discovery_url so remote nodes can resolve this endpoint",
            hub_host,
        )
    # Public scheme comes from operator configuration only — never from
    # client-supplied X-Forwarded-Proto or the ASGI scheme (both reflectable
    # through the proxy): same hardening as #1911/#1875 F7 (#1925).
    public_scheme = (os.getenv("AITBC_PROTOCOL") or "https").lower()
    if public_scheme not in ("http", "https"):
        public_scheme = "https"
    public_rpc = os.getenv("RPC_PUBLIC_ENDPOINT") or _advertised_rpc_url(hub_host, public_scheme)
    credentials: dict[str, Any] = {
        "chain_id": island_chain_id,
        "island_id": island_id,
        "island_name": island_name,
        "rpc_endpoint": public_rpc,
    }

    # Optionally include genesis metadata if we can find a local genesis file.
    data_dir = DATA_DIR / "data"
    genesis_candidates = [
        data_dir / settings.chain_id / "genesis.json",
        data_dir / island_chain_id / "genesis.json",
        data_dir / "genesis.json",
    ]
    if genesis_block_hash := _read_genesis_block_hash(genesis_candidates):
        credentials["genesis_block_hash"] = genesis_block_hash
    else:
        _logger.warning(
            "Join credentials: no genesis.json found under %s — genesis_block_hash omitted (checked chain ids %s, %s)",
            data_dir,
            settings.chain_id,
            island_chain_id,
        )

    keystore_path = KEYSTORE_DIR / "validator_keys.json"
    if genesis_address := _read_first_validator_key(keystore_path):
        credentials["genesis_address"] = genesis_address

    return credentials


def _read_genesis_block_hash(genesis_candidates: list[Path]) -> str:
    """Return the first block hash from the first readable genesis.json."""
    for genesis_path in genesis_candidates:
        try:
            found = genesis_path.exists()
        except OSError:
            continue
        if not found:
            continue
        try:
            with open(genesis_path) as f:
                genesis_data = json.load(f)
            blocks = genesis_data.get("blocks", [])
            if blocks:
                return str(blocks[0].get("hash", ""))
        except (OSError, json.JSONDecodeError):
            pass
        break
    return ""


def _read_first_validator_key(keystore_path: Path) -> str:
    """Return the first key id in validator_keys.json, or "" if unreadable."""
    try:
        if keystore_path.exists():
            with open(keystore_path) as f:
                keys = json.load(f)
            for key_id in keys:
                return str(key_id)
    except (OSError, json.JSONDecodeError):
        pass
    return ""


def _island_members(island_manager: Any, island_id: str) -> list[dict[str, Any]]:
    """Return known members of an island as simple dicts."""
    members: list[dict[str, Any]] = []
    island = island_manager.get_island_info(island_id)
    if island is not None and island.is_hub:
        # Deferred import: multi_chain_manager pulls in the consensus stack;
        # keeping it out of module scope avoids an import cycle through the
        # rpc router. base_ports_from_env is the same P2P_BIND_PORT read the
        # manager itself uses (default 7070, the live relay bind).
        from ..network.multi_chain_manager import base_ports_from_env

        members.append(
            {
                "node_id": island_manager.local_node_id,
                "is_hub": True,
                "address": _hub_advertised_host(),
                "port": base_ports_from_env()[1],
            }
        )
    for peer_id in island_manager.island_peers.get(island_id, set()):
        members.append({"node_id": peer_id, "is_hub": False})
    return members


_UPSTREAM_PROBE_TTL_SECONDS = 30.0
_UPSTREAM_PROBE_TIMEOUT_SECONDS = 2.0
_upstream_probe_cache: dict[str, Any] = {"at": 0.0, "count": 0}


def _hub_rpc_base() -> str | None:
    """The follower's upstream hub RPC base, or None when unconfigured."""
    raw = (os.getenv("HUB_RPC_URL") or "").strip().rstrip("/")
    return raw or None


def _local_node_id() -> str:
    """This node's lease identity — the exact resolution the node process
    uses for its subscription registration (main.py): NODE_ID env first,
    then the configured p2p node id."""
    return os.getenv("NODE_ID", settings.p2p_node_id or "unknown-node")


async def _probe_upstream_lease(base: str, node_id: str) -> bool:
    """True when the hub reports this node's lease as live (#3978).

    Lease-truth, not reachability: the v1 probe counted any HTTP answer,
    so a dead/expired/revoked lease on a reachable hub still read as
    connected — a false green in exactly the incident class the metric
    exists for. ``HUB_RPC_URL`` already carries the ``/rpc`` suffix in the
    fleet layout, so the lease route hangs off the base directly. Only a
    200 whose body says ``valid`` counts; 404 (no lease), an expired row,
    an auth refusal, and transport failure all read as disconnected.
    """
    key = os.environ.get("BLOCKCHAIN_RPC_API_KEY")
    headers = {"X-API-Key": key} if key else {}
    try:
        import httpx

        async with httpx.AsyncClient(timeout=_UPSTREAM_PROBE_TIMEOUT_SECONDS) as client:
            resp = await client.get(f"{base}/lease/{node_id}", headers=headers)
        if resp.status_code != 200:
            return False
        return bool(resp.json().get("valid"))
    # any probe failure reads as no live lease
    except Exception as e:  # noqa: BLE001
        _logger.debug("upstream lease probe failed for %s: %s", base, type(e).__name__)
        return False


async def _upstream_peer_count() -> int:
    """1 when this follower can reach its upstream hub, else 0.

    ``peer_count`` otherwise only tracks inbound lease subscribers and P2P
    gossip peers — a follower has neither, so it reported 0 while actively
    following the island (#3975). The follower's real island link is its
    outbound subscription to the hub, so the count reads the lease itself
    on the hub (#3978): +1 only while the upstream lease is live. A dead,
    expired or revoked lease on a reachable hub reads 0 — the metric fails
    honestly in the incident class it exists for. Cached briefly so a probe
    never runs more than once per TTL.
    """
    base = _hub_rpc_base()
    if not base:
        return 0
    now = time.time()
    if now - float(_upstream_probe_cache["at"]) < _UPSTREAM_PROBE_TTL_SECONDS:
        return int(_upstream_probe_cache["count"])
    count = 1 if await _probe_upstream_lease(base, _local_node_id()) else 0
    _upstream_probe_cache["at"] = now
    _upstream_probe_cache["count"] = count
    return count


async def _subscriber_peer_count() -> int:
    """Count active lease-tracker subscribers as island peers.

    The island manager's ``peer_count`` only tracks P2P gossip peers, so it
    stays at 0 even when followers are connected via the lease-based block
    subscription. Counting subscribers here gives the operator a real view
    of how many nodes are actively following this hub.
    """
    try:
        from ..lease_tracker import lease_tracker

        subscribers = await lease_tracker.get_valid_subscribers()
        return len(subscribers)
    # count probe failure reports 0 subscribers
    except Exception as e:  # noqa: BLE001
        _logger.debug("subscriber count probe failed: %s", type(e).__name__)
        return 0


def join_island(payload: JoinIslandRequest, request: Request | None = None) -> JoinIslandResponse:
    """
    Join an island for edge compute operations.
    Calls IslandManager.join_island to register the node as a member of the specified island.
    Returns full island credentials and is idempotent: if the island is already joined,
    success is still true and the response contains the existing membership details.
    """
    island_manager = get_island_manager()
    if island_manager is None:
        raise HTTPException(status_code=503, detail="Island manager not available")

    # Idempotent join: try to register, but still return the island info if already a member.
    joined = island_manager.join_island(
        island_id=payload.island_id,
        island_name=payload.island_name,
        chain_id=payload.chain_id,
        is_hub=payload.is_hub,
        role=payload.role,
    )

    island = island_manager.get_island_info(payload.island_id)
    if island is None:
        # The join failed and the island is unknown.
        return JoinIslandResponse(
            success=False,
            island_id=payload.island_id,
            island_name=payload.island_name,
            island_chain_id=payload.island_id,
            status="failed",
            message=f"Island {payload.island_id} is not known on this hub",
            credentials={},
            members=[],
        )

    chain_id = island.chain_id or (payload.chain_id if isinstance(payload.chain_id, str) else payload.chain_id[0])
    credentials = _build_join_credentials(island.island_id, island.island_name, chain_id)
    members = _island_members(island_manager, island.island_id)

    status = "joined" if joined else "already_member"
    message = (
        f"Successfully joined island {island.island_name}" if joined else f"Already a member of island {island.island_name}"
    )

    return JoinIslandResponse(
        success=True,
        island_id=island.island_id,
        island_name=island.island_name,
        island_chain_id=chain_id,
        status=status,
        message=message,
        credentials=credentials,
        members=members,
    )


def leave_island(payload: LeaveIslandRequest, request: Request | None = None) -> LeaveIslandResponse:
    """
    Leave an island.
    Calls IslandManager.leave_island to remove the node from the specified island.
    """
    island_manager = get_island_manager()
    if island_manager is None:
        raise HTTPException(status_code=503, detail="Island manager not available")

    result_code = island_manager.leave_island(payload.island_id)

    if result_code == "left":
        return LeaveIslandResponse(
            success=True,
            island_id=payload.island_id,
            status="left",
            code="left",
            message=f"Successfully left island {payload.island_id}",
        )
    message = (
        f"Not a member of island {payload.island_id}"
        if result_code == "not_member"
        else f"Cannot leave the default island {payload.island_id}"
    )
    return LeaveIslandResponse(
        success=False,
        island_id=payload.island_id,
        status=result_code,
        code=result_code,
        message=message,
    )


async def list_islands() -> dict[str, Any]:
    """
    List all islands that the node is a member of.
    Calls IslandManager.get_all_islands to retrieve island memberships.
    """
    island_manager = get_island_manager()
    if island_manager is None:
        raise HTTPException(status_code=503, detail="Island manager not available")

    islands = island_manager.get_all_islands()
    subscriber_count = await _subscriber_peer_count()
    needs_upstream = any(not island.is_hub for island in islands)
    upstream_count = await _upstream_peer_count() if needs_upstream else 0

    return {
        "islands": [
            {
                "island_id": island.island_id,
                "island_name": island.island_name,
                "chain_id": island.chain_id,
                "chain_ids": island.chain_ids,
                "status": island.status.value,
                "role": getattr(island, "role", "unknown"),
                "peer_count": island.peer_count + subscriber_count + (0 if island.is_hub else upstream_count),
                "is_hub": island.is_hub,
                "joined_at": island.joined_at,
            }
            for island in islands
        ],
        "total": len(islands),
    }


async def get_island(island_id: str) -> dict[str, Any]:
    """
    Get details about a specific island.
    Calls IslandManager.get_island_info to retrieve island membership details.
    """
    island_manager = get_island_manager()
    if island_manager is None:
        raise HTTPException(status_code=503, detail="Island manager not available")

    island = island_manager.get_island_info(island_id)

    if island is None:
        raise HTTPException(status_code=404, detail=f"Island {island_id} not found")

    subscriber_count = await _subscriber_peer_count()
    upstream_count = 0 if island.is_hub else await _upstream_peer_count()

    return {
        "island_id": island.island_id,
        "island_name": island.island_name,
        "chain_id": island.chain_id,
        "chain_ids": island.chain_ids,
        "status": island.status.value,
        "role": getattr(island, "role", "unknown"),
        "peer_count": island.peer_count + subscriber_count + upstream_count,
        "is_hub": island.is_hub,
        "joined_at": island.joined_at,
    }


def request_bridge(payload: BridgeRequestRequest, request: Request | None = None) -> BridgeRequestResponse:
    """
    Request a bridge to another island for cross-island communication.
    Calls IslandManager.request_bridge to initiate a bridge request.
    """
    island_manager = get_island_manager()
    if island_manager is None:
        raise HTTPException(status_code=503, detail="Island manager not available")

    request_id = island_manager.request_bridge(payload.target_island_id)

    if request_id:
        return BridgeRequestResponse(
            success=True,
            request_id=request_id,
            target_island_id=payload.target_island_id,
            status="pending",
            message=f"Bridge request {request_id} submitted for {payload.target_island_id}",
        )
    else:
        return BridgeRequestResponse(
            success=False,
            request_id="",
            target_island_id=payload.target_island_id,
            status="failed",
            message=f"Failed to request bridge to {payload.target_island_id} (may already be a member)",
        )
