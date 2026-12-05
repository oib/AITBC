"""
Core blockchain router.
"""

import os
from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, Depends, Request
from sqlalchemy import func
from sqlmodel import select

from aitbc.rate_limiting import client_ip_for_rate_limit, rate_limit

from ...chain_id import resolve_chain_id
from ...config import settings
from ...database import session_scope
from ...logger import get_logger
from ...models import Account, Transaction
from ..escrow_routes import verify_rpc_fleet_read_key
from ..accounts import (
    create_account,
    get_account,
    get_account_alias,
    get_balance_breakdown,
    get_state_delta,
    get_state_snapshot,
    get_supply,
    list_accounts,
    reconcile_balance,
)
from ..blocks import get_block, get_blocks_range, get_genesis_allocations, get_head, import_block
from ..chains import (
    ChainActionRequest,
    ChainActionResponse,
    ChainBackupRequest,
    ChainRestoreRequest,
    backup_chain_db,
    list_chains,
    restore_chain_db,
    start_chain,
    stop_chain,
)
from ..gossip import GetLogsRequest, GetLogsResponse, get_logs
from ..sync import export_chain, export_chain_ndjson, force_sync, get_sync_config, import_chain
from ..escrow_routes import verify_rpc_api_key, verify_rpc_export_key
from ..transactions import (
    TransactionRequest,
    query_transactions,
    match_market,
    submit_market_transaction,
    submit_transaction,
)
from ..utils import get_chain_id

_logger = get_logger(__name__)

router = APIRouter(tags=["core"])


def _node_version() -> str:
    """Honest version string for ``/rpc/network-info`` (#2417).

    ``AITBC_VERSION`` env override wins (build/deploy stamping), then the
    canonical ``aitbc`` package version. Never a stale literal — when neither
    is available the key reports ``"unknown"`` rather than a fabricated
    release number."""
    env_version = os.getenv("AITBC_VERSION")
    if env_version:
        return env_version
    try:
        from aitbc._version import __version__ as package_version
    # version introspection must never break the route
    except Exception:  # noqa: BLE001
        return "unknown"
    return package_version or "unknown"


@router.get(
    "/genesis_allocations",
    summary="Get genesis allocations from blockchain",
    dependencies=[Depends(verify_rpc_fleet_read_key)],
)
@rate_limit(rate=200, per=60)
def get_genesis_allocations_route(request: Request, chain_id: str | None = None) -> dict[str, Any]:
    """Get genesis allocations from genesis block metadata for RPC bootstrap"""
    return get_genesis_allocations(request, chain_id)  # type: ignore[no-any-return]


@router.get("/chain/head", summary="Get current chain head (compatibility alias)")
@rate_limit(rate=200, per=60)
def get_chain_head_alias_route(request: Request, chain_id: str | None = None) -> dict[str, Any]:
    """Get current chain head (alias for /head). Logs caller to identify stale clients."""
    _logger.info(
        "Chain head alias called: path=%s client=%s user_agent=%s",
        request.url.path,
        request.client.host if request.client else "unknown",
        request.headers.get("user-agent", "unknown"),
    )
    return get_head(request, chain_id)  # type: ignore[no-any-return]


@router.head("/head", include_in_schema=False)
@router.get("/head", summary="Get current chain head")
@rate_limit(rate=200, per=60)
def get_head_route(request: Request, chain_id: str | None = None) -> dict[str, Any]:
    """Get current chain head"""
    return get_head(request, chain_id)  # type: ignore[no-any-return]


@router.get("/height", summary="Get current chain height")
@rate_limit(rate=200, per=60)
def get_height_route(request: Request, chain_id: str | None = None) -> dict[str, Any]:
    """Get current chain height"""
    head = get_head(request, chain_id)
    return {"height": head.get("height", 0)}


@router.get("/proposer", summary="Get the current block proposer address")
@rate_limit(rate=60, per=60)
def get_proposer_route(request: Request) -> dict[str, Any]:  # noqa: ARG001
    """Return the block proposer address for this hub.

    Follower/customer nodes use this to build escrow transactions without
    reaching the private /health endpoint of the blockchain RPC.
    """
    return {
        "proposer_id": settings.proposer_id,
        "chain_id": settings.chain_id,
        "supported_chains": [c.strip() for c in settings.supported_chains.split(",") if c.strip()],
    }


@router.get("/blocks/{height}", summary="Get block by height")
@rate_limit(rate=200, per=60)
def get_block_route(request: Request, height: int, chain_id: str | None = None) -> dict[str, Any]:
    """Get block by height"""
    return get_block(request, height, chain_id)  # type: ignore[no-any-return]


def _log_legacy_block_caller(request: Request) -> None:
    client_host = client_ip_for_rate_limit(request)
    user_agent = request.headers.get("user-agent", "unknown")
    _logger.info(
        "Legacy /rpc/block called by %s (UA: %s) path=%s",
        client_host,
        user_agent,
        request.url.path,
    )


@router.get("/block", summary="Get a block (head by default, or by query height)")
@rate_limit(rate=200, per=60)
def get_block_alias_route(request: Request, height: int | None = None, chain_id: str | None = None) -> dict[str, Any]:
    """Get the head block, or a specific block if height is provided."""
    _log_legacy_block_caller(request)
    if height is None:
        head = get_head(request, chain_id)
        height = head.get("height", 0)
    return get_block(request, height, chain_id)  # type: ignore[no-any-return]


@router.get("/block/{height}", summary="Get block by height (singular alias)")
@rate_limit(rate=200, per=60)
def get_block_path_alias_route(request: Request, height: int, chain_id: str | None = None) -> dict[str, Any]:
    """Get block by height (singular alias for /blocks/{height})."""
    _log_legacy_block_caller(request)
    return get_block(request, height, chain_id)  # type: ignore[no-any-return]


@router.get("/blocks-range", summary="Get blocks in height range")
@rate_limit(rate=200, per=60)
def get_blocks_range_route(
    request: Request,
    start: int | None = None,
    end: int | None = None,
    limit: int | None = None,
    include_tx: bool = True,
    chain_id: str | None = None,
) -> dict[str, Any]:
    """Get blocks in a height range.

    Either specify ``start`` and ``end`` (inclusive height range), or
    ``limit`` (returns the most recent N blocks from the chain head).
    If neither is provided, defaults to start=0, end=10.
    """
    if limit is not None and start is None and end is None:
        # Resolve the current head and compute the range
        from ..blocks import get_head

        head_result = get_head(request, chain_id)
        head_height = head_result.get("height", 0)
        end = head_height
        start = max(0, head_height - limit + 1)
    else:
        start = start or 0
        end = end if end is not None else 10
    return get_blocks_range(request, start, end, include_tx, chain_id)  # type: ignore[no-any-return]


@router.get("/info", summary="Get blockchain information")
@rate_limit(rate=200, per=60)
def get_info_route(request: Request, chain_id: str | None = None) -> dict[str, Any]:
    """Get comprehensive blockchain information including transactions, accounts, and genesis parameters"""
    head = get_head(request, chain_id)
    resolved_chain_id = get_chain_id(chain_id)

    with session_scope(resolved_chain_id) as session:
        total_transactions = session.exec(
            select(func.count()).select_from(Transaction).where(Transaction.chain_id == resolved_chain_id)
        ).one()
        total_accounts = session.exec(
            select(func.count()).select_from(Account).where(Account.chain_id == resolved_chain_id)
        ).one()

    # Use the actual settings fields; there is no difficulty in PoA, so omit it.
    genesis_params = {
        "block_time_seconds": settings.block_time_seconds,
        "max_block_size_bytes": settings.max_block_size_bytes,
    }

    return {
        "chain_id": resolve_chain_id(),
        "height": head.get("height", 0),
        "total_transactions": total_transactions,
        "total_accounts": total_accounts,
        "genesis_params": genesis_params,
        "last_block_hash": head.get("hash", ""),
        "timestamp": head.get("timestamp", datetime.now(UTC).isoformat()),
    }


@router.get("/status", summary="Get node status (alias for /info)")
@rate_limit(rate=200, per=60)
def get_status_route(request: Request, chain_id: str | None = None) -> dict[str, Any]:
    """Get node status - alias for /info endpoint"""
    return get_info_route(request, chain_id)  # type: ignore[no-any-return]


@router.head("/network-info", include_in_schema=False)
@router.get("/network-info", summary="Get network information for joining")
@rate_limit(rate=100, per=60)
def get_network_info_route(request: Request) -> dict[str, Any]:
    """Get network configuration for open-island joining.

    Public URLs are built from operator configuration only
    (``AITBC_PROTOCOL``/``AITBC_HOSTNAME``, then the node FQDN) — never
    from client-supplied ``Host``/``X-Forwarded-*`` headers (#1911): this
    endpoint is reachable through nginx, and reflecting those headers
    would let any caller mint join URLs pointing at an attacker host.
    Shares ``_join_public_base_url`` with ``/rpc/join`` (#1875 F7).
    """
    import json

    from .subscription import _join_public_base_url

    base_url = _join_public_base_url()
    hostname = base_url.split("://", 1)[1]
    rpc_url = f"{base_url}/rpc"
    wss_url = base_url.replace("https://", "wss://").replace("http://", "ws://")
    subscribe_url = f"{wss_url}/rpc/subscribe/ws"

    # 3. P2P/gossip relay endpoint. Bind-all means we advertise the public
    # hostname; a specific bind host is used as-is (e.g. a private relay).
    p2p_host = settings.p2p_bind_host or "0.0.0.0"
    p2p_port = settings.p2p_bind_port or 8200
    p2p_hostname = hostname if p2p_host in ("0.0.0.0", "127.0.0.1") else p2p_host
    p2p_endpoint = f"{p2p_hostname}:{p2p_port}"

    # 4. Identity and chain metadata from settings.
    p2p_node_id = settings.p2p_node_id or settings.proposer_id or "unknown"
    chain_id = resolve_chain_id()
    supported = [c.strip() for c in settings.supported_chains.split(",") if c.strip()]
    if not supported and chain_id:
        supported = [chain_id]

    island_id = settings.island_id or f"{chain_id}-island"

    # 5. Public validator set (used by joining validators to verify auth).
    validators: list[dict[str, Any]] = []
    try:
        validators = json.loads(settings.validator_set or "[]")
    except json.JSONDecodeError:
        pass

    # 6. Role is server-controlled; do not let callers override it.
    if settings.is_hub:
        role = "hub"
    elif settings.blockchain_mode in ("validator", "follower"):
        role = settings.blockchain_mode
    else:
        role = "follower"

    gossip_url = f"{wss_url}/rpc/gossip/ws"
    # Per-chain dial URLs (#1258). ``gossip_url`` has no ``?chain=``, which a
    # host serving more than one gossip chain refuses (1008); this map names
    # every chain the host can actually serve gossip for. Additive: existing
    # consumers keep reading ``gossip_websocket_url`` unchanged.
    from urllib.parse import quote

    from ..websocket import _connectable_chain_ids

    gossip_urls = {c: f"{gossip_url}?chain={quote(c, safe='')}" for c in _connectable_chain_ids()}
    gossip_auth_required = settings.gossip_auth_enabled

    payload: dict[str, Any] = {
        # Legacy aliases (kept for backward compatibility)
        "p2p_endpoint": p2p_endpoint,
        "p2p_node_id": p2p_node_id,
        "rpc_endpoint": rpc_url,
        "wss_subscription_endpoint": subscribe_url,
        # Public, machine-readable contract
        "node_id": p2p_node_id,
        "chain_id": chain_id,
        "island_id": island_id,
        "network_type": "open_island",
        "supported_chains": supported,
        "is_hub": settings.is_hub,
        "role": role,
        "public_rpc_url": rpc_url,
        "public_peer_endpoint": f"{base_url}:{p2p_port}" if p2p_port != 443 else base_url,
        "subscription_websocket_url": subscribe_url,
        "gossip_websocket_url": gossip_url,
        "gossip_websocket_urls": gossip_urls,
        "gossip_auth_required": gossip_auth_required,
        "validators": validators,
        "version": _node_version(),
        "default_peer_rpc_url": base_url,
        "connection_instructions": (
            f"Set default_peer_rpc_url={base_url} and enable subscription "
            f"(subscription_enabled=true, subscription_transport=websocket). "
            f"Register via POST {base_url}/rpc/subscribe, then receive blocks via "
            f"WebSocket at {subscribe_url}. Extend the lease with POST {base_url}/rpc/heartbeat."
        ),
        "bootstrap": {
            # Self-serve joining: the sanitized env + genesis are public, and
            # /rpc/join issues a node-bound peer key for /rpc/subscribe. The
            # node's real env files stay private (V23-58) — bootstrap.env is an
            # allowlist-rendered copy, never the file with key material.
            "bootstrap_env_url": f"{base_url}/agent/bootstrap.env",
            "genesis_json_url": f"{base_url}/agent/genesis.json",
            "join_url": f"{base_url}/rpc/join",
            "docs_url": f"{base_url}/agent/openapi.json",
            "provisioning": "self_serve",
        },
        "join": {
            "steps": [
                f"curl -o /etc/aitbc/blockchain.env {base_url}/agent/bootstrap.env",
                f"curl -o /etc/aitbc/genesis.json {base_url}/agent/genesis.json",
                "Create /etc/aitbc/node.env with a unique NODE_ID",
                f"curl -X POST {base_url}/rpc/join -d '{{\"node_id\":\"<NODE_ID>\"}}' -H 'Content-Type: application/json' and store the returned peer key as BLOCKCHAIN_RPC_API_KEY",
                f"Set default_peer_rpc_url={base_url} in node.env",
                f"Start aitbc-blockchain-node.service and register at {base_url}/rpc/subscribe",
            ]
        },
        "api_gateway": f"{base_url}/api",
    }
    # #2417: contact_email is opt-in — the key is omitted entirely when the
    # operator has not configured CONTACT_EMAIL (the default is empty), so
    # joiners never see a fabricated "operator@aitbc.invalid" placeholder.
    if settings.contact_email:
        payload["contact_email"] = settings.contact_email
    return payload


@router.post("/importBlock", summary="Import a block", dependencies=[Depends(verify_rpc_api_key)])
@rate_limit(rate=50, per=60)
async def import_block_route(request: Request, block_data: dict) -> dict[str, Any]:
    """Import a block into the blockchain"""
    return await import_block(request, block_data)  # type: ignore[no-any-return]


@router.post("/transaction", summary="Submit transaction")
@rate_limit(rate=50, per=60)
def submit_transaction_route(request: Request, tx_data: TransactionRequest) -> dict[str, Any]:
    """Submit a new transaction to the mempool"""
    return submit_transaction(request, tx_data)  # type: ignore[no-any-return]


@router.get("/mempool", summary="Get pending transactions")
@rate_limit(rate=200, per=60)
def get_mempool_api_route(
    request: Request,
    chain_id: str | None = None,
    limit: int = 100,
    nonce_view: bool = False,
    sender: str | None = None,
) -> dict[str, Any]:
    """Get pending transactions from mempool.

    ``nonce_view=true`` opts into the rejection-aware nonce classification
    (#2745): entries whose exact hash already carries a durable rejected (or
    height-sealed confirmed) row stop occupying their nonce slot, and the
    response carries ``nonce_view_complete`` so callers can tell a classified
    empty slot from an unclassifiable one. Legacy callers see the unchanged
    listing.

    ``sender`` scopes the listing to one sender's pending entries (#4216)
    so a low-fee entry cannot hide behind the global fee-desc top-N.
    """
    # Import locally to avoid circular dependency
    from ..transactions import get_mempool

    return get_mempool(request, chain_id, limit, nonce_view=nonce_view, sender=sender)  # type: ignore[no-any-return]


@router.post("/transactions/market", summary="Submit market transaction")
@rate_limit(rate=50, per=60)
def submit_market_transaction_route(request: Request, tx_data: dict[str, Any]) -> dict[str, Any]:
    """Submit a market transaction"""
    return submit_market_transaction(request, tx_data)  # type: ignore[no-any-return]


@router.get("/transactions/market/match", summary="Match market offers")
@rate_limit(rate=10, per=60)
def match_market_route(request: Request, chain_id: str | None = None, limit: int = 500) -> dict[str, Any]:
    """Return active market listings for price discovery / matching."""
    return match_market(request, chain_id, limit)  # type: ignore[no-any-return]


@router.get("/transactions", summary="Query transactions")
@rate_limit(rate=200, per=60)
def query_transactions_route(
    request: Request,
    transaction_type: str | None = None,
    island_id: str | None = None,
    pair: str | None = None,
    status: str | None = None,
    order_id: str | None = None,
    user_id: str | None = None,
    limit: int | None = 100,
    chain_id: str | None = None,
    address: str | None = None,
    job_id: str | None = None,
    sender: str | None = None,
    recipient: str | None = None,
    before_id: int | None = None,
) -> list[dict[str, Any]]:
    """Query transactions with optional filters"""
    return query_transactions(  # type: ignore[no-any-return]
        request,
        transaction_type,
        island_id,
        pair,
        status,
        order_id,
        user_id,
        limit,
        chain_id,
        address,
        job_id,
        sender,
        recipient,
        before_id,
    )


@router.get("/transaction/{tx_hash}", summary="Get one transaction by hash")
@rate_limit(rate=200, per=60)
def get_transaction_route(request: Request, tx_hash: str, chain_id: str | None = None) -> dict[str, Any]:
    """Look up a single transaction by hash; 404 when the chain does not have it."""
    from ..transactions import get_transaction

    return get_transaction(request, tx_hash, chain_id)  # type: ignore[no-any-return]


@router.get(
    "/governance/sealed-proposal/{proposal_id}",
    summary="Get the sealed GOVERNANCE_PROPOSE and its execution payload",
)
@rate_limit(rate=200, per=60)
def get_sealed_governance_proposal_route(request: Request, proposal_id: str, chain_id: str | None = None) -> dict[str, Any]:
    """The canonical, every-node answer for what a proposal id committed on
    chain — the source of the execution_payload a v13 EXECUTE binds to
    (GAP-PROPOSAL-SHOW-1). Deliberately not ``/governance/proposal/{id}``:
    that path already serves the node-local ``governance_proposal`` table
    (voting view, populated only on the host that served the create RPC),
    which can never be a consensus input."""
    from ..transactions import get_sealed_governance_proposal

    return get_sealed_governance_proposal(request, proposal_id, chain_id)  # type: ignore[no-any-return]


@router.get("/accounts", summary="List accounts")
@rate_limit(rate=10, per=60)
def list_accounts_route(
    request: Request,
    limit: int = 100,
    offset: int = 0,
    cursor: str | None = None,
    chain_id: str | None = None,
) -> dict[str, Any]:
    """List blockchain accounts with optional pagination."""
    return list_accounts(request, chain_id, limit, offset, cursor)  # type: ignore[no-any-return]


@router.get("/supply", summary="Get AIT supply aggregate")
def get_supply_route(request: Request, chain_id: str | None = None) -> dict[str, Any]:
    """Circulating and total supply over the committed account table (read-only)."""
    return get_supply(request, chain_id)  # type: ignore[no-any-return]


@router.get("/account/{address}", summary="Get account information")
@rate_limit(rate=200, per=60)
def get_account_route(request: Request, address: str, chain_id: str | None = None) -> dict[str, Any]:
    """Get account information"""
    return get_account(request, address, chain_id)  # type: ignore[no-any-return]


@router.get("/accounts/{address}", summary="Get account information (alias)")
@rate_limit(rate=200, per=60)
def get_account_alias_route(request: Request, address: str, chain_id: str | None = None) -> dict[str, Any]:
    """Get account information (alias endpoint)"""
    return get_account_alias(request, address, chain_id)  # type: ignore[no-any-return]


@router.get("/state/snapshot", summary="Get full account state snapshot")
@rate_limit(rate=10, per=60)
def get_state_snapshot_route(request: Request, chain_id: str | None = None) -> dict[str, Any]:
    """Return all accounts and the computed state root for follower state sync."""
    return get_state_snapshot(request, chain_id)


@router.get("/state/delta", summary="Get state delta between two heights")
@rate_limit(rate=10, per=60)
def get_state_delta_route(request: Request, from_height: int, to_height: int, chain_id: str | None = None) -> dict[str, Any]:
    """Return state diff for delta sync — only changed accounts."""
    return get_state_delta(request, from_height, to_height, chain_id)


@router.post("/register-account", summary="Report the on-chain state of an account address")
@rate_limit(rate=100, per=60)
def create_account_route(request: Request, account_data: dict) -> dict[str, Any]:
    """Report the on-chain state of an account address.

    Does not write to the account table: rows committed outside consensus desync the
    state root. The account is created by the first transaction that credits it.
    """
    return create_account(request, account_data)  # type: ignore[no-any-return]


@router.get("/balance/{address}", summary="Get detailed balance breakdown")
@rate_limit(rate=100, per=60)
def get_balance_breakdown_route(request: Request, address: str, chain_id: str | None = None) -> dict[str, Any]:
    """Get detailed balance breakdown"""
    return get_balance_breakdown(request, address, chain_id)  # type: ignore[no-any-return]


@router.get("/balance/{address}/reconcile", summary="Reconcile balance")
@rate_limit(rate=20, per=60)
def reconcile_balance_route(request: Request, address: str, chain_id: str | None = None) -> dict[str, Any]:
    """Reconcile account balance against all recorded operations"""
    return reconcile_balance(request, address, chain_id)  # type: ignore[no-any-return]


# Fleet-key auth, not issued join keys: force_sync fetches a *peer's*
# export-chain, and each fleet node holds its own BLOCKCHAIN_RPC_API_KEY —
# the peer accepts this node's key via its BLOCKCHAIN_RPC_API_KEY_PEERS list.
# Issued /rpc/join keys are self-serve and must not unlock a full chain
# export (#1871; RPC-EXPORT-1 had already removed the fully-public route).
@router.get("/export-chain", summary="Export full chain state", dependencies=[Depends(verify_rpc_export_key)])
@rate_limit(rate=200, per=60)
def export_chain_route(request: Request, chain_id: str | None = None) -> Any:
    """Export full chain state as JSON for manual synchronization"""
    return export_chain(request, chain_id)


# NDJSON sibling of /export-chain: force_sync prefers it so large chains
# never materialize as one parsed object graph inside the worker (#4075).
@router.get(
    "/export-chain-stream",
    summary="Export full chain state as NDJSON",
    dependencies=[Depends(verify_rpc_export_key)],
)
@rate_limit(rate=200, per=60)
def export_chain_stream_route(request: Request, chain_id: str | None = None) -> Any:
    """Stream chain state as newline-delimited JSON rows"""
    return export_chain_ndjson(request, chain_id)


@router.post("/import-chain", summary="Import chain state", dependencies=[Depends(verify_rpc_api_key)])
@rate_limit(rate=50, per=60)
async def import_chain_route(request: Request, import_data: dict) -> dict[str, Any]:
    """Import chain state from JSON for manual synchronization"""
    return await import_chain(request, import_data)  # type: ignore[no-any-return]


@router.post("/force-sync", summary="Force reorg to specified peer", dependencies=[Depends(verify_rpc_api_key)])
@rate_limit(rate=50, per=60)
async def force_sync_route(request: Request, peer_data: dict) -> dict[str, Any]:
    """Force blockchain reorganization to sync with specified peer"""
    return await force_sync(request, peer_data)  # type: ignore[no-any-return]


@router.get(
    "/sync/config", summary="Get sync optimization configuration (v0.6.2)", dependencies=[Depends(verify_rpc_fleet_read_key)]
)
@rate_limit(rate=200, per=60)
def get_sync_config_route(request: Request) -> dict[str, Any]:
    """Get sync optimization configuration"""
    return get_sync_config(request)  # type: ignore[no-any-return]


@router.post("/eth_getLogs", summary="Query smart contract event logs")
@rate_limit(rate=200, per=60)
def get_logs_route(request: Request, logs_request: GetLogsRequest, chain_id: str | None = None) -> GetLogsResponse:
    """Query smart contract event logs using eth_getLogs-compatible endpoint"""
    return get_logs(request, logs_request, chain_id)  # type: ignore[no-any-return]


@router.post("/chains/start", summary="Start a secondary chain (v0.6.4)", dependencies=[Depends(verify_rpc_api_key)])
@rate_limit(rate=10, per=60)
async def start_chain_route(request: Request, body: ChainActionRequest) -> ChainActionResponse:
    """Start a secondary chain instance via MultiChainManager"""
    return await start_chain(body)


@router.post("/chains/stop", summary="Stop a secondary chain (v0.6.4)", dependencies=[Depends(verify_rpc_api_key)])
@rate_limit(rate=10, per=60)
async def stop_chain_route(request: Request, body: ChainActionRequest) -> ChainActionResponse:
    """Stop a secondary chain instance via MultiChainManager"""
    return await stop_chain(body)


@router.get("/chains", summary="List all chain instances (v0.6.4)", dependencies=[Depends(verify_rpc_fleet_read_key)])
@rate_limit(rate=100, per=60)
def list_chains_route(request: Request) -> dict[str, Any]:  # noqa: ARG001
    """List all chain instances managed by the MultiChainManager"""
    return list_chains()


@router.post(
    "/chains/{chain_id}/backup",
    summary="Back up a chain database to a node-local directory (#4126)",
    dependencies=[Depends(verify_rpc_api_key)],
)
@rate_limit(rate=10, per=60)
def backup_chain_route(chain_id: str, body: ChainBackupRequest) -> dict[str, Any]:
    """Snapshot ``chain.db`` via the sqlite3 backup API into ``backup_path``."""
    return backup_chain_db(chain_id, body)


@router.post(
    "/chains/restore",
    summary="Restore a chain database from a backup artifact (#4126)",
    dependencies=[Depends(verify_rpc_api_key)],
)
@rate_limit(rate=10, per=60)
def restore_chain_route(body: ChainRestoreRequest) -> dict[str, Any]:
    """Restore ``chain.db`` from a .db/.db.gz artifact; refuses while running."""
    return restore_chain_db(body)
