"""Additional AITBC RPC router tools for the MCP server.

This module is imported by aitbc_mcp_server.py after the core helpers and
server are defined. It registers more read-only and mutating HTTP/RPC tools
without making the main file unmanageable.
"""

from __future__ import annotations

import json
import os
import re
from decimal import Decimal
from pathlib import Path

from typing import Annotated, Any

from mcp.types import ToolAnnotations

from pydantic import Field

from aitbc.textsafety import sanitize_chain_obj, sanitize_chain_text
from aitbc_mcp_server import (
    HTTP_SERVICE_NAMES,
    NodeRole,
    _build_dry_run,
    _execution_context,
    _host_for_role,
    _http_dry_run_command,
    _http_read_tool,
    _json,
    _run_http,
    mcp,
)


# ---------------------------------------------------------------------------
# HTTP write helper for mutating RPC calls
# ---------------------------------------------------------------------------


def _http_write_tool(
    role: str | None,
    host: str | None,
    service: str,
    path: str,
    body: dict[str, Any],
    dry_run: bool,
    confirm: bool,
    timeout: int = 120,
    auth: str = "none",
) -> str:
    """Run a mutating HTTP call with dry-run and confirmation gates via the CLI."""
    target = _host_for_role(role, host)
    if service not in HTTP_SERVICE_NAMES:
        return _json(
            {
                "error": f"unknown HTTP service: {service}",
                "known_services": sorted(HTTP_SERVICE_NAMES),
            }
        )

    command = _http_dry_run_command(service, path, "POST", None, body, auth)

    if dry_run:
        return _json(_build_dry_run("Set dry_run=false and confirm=true to execute.", command, host=target))
    if not confirm:
        return _json(
            {
                "error": "Confirmation required",
                "command": command,
                **_execution_context(target),
                "note": "This is a destructive RPC call. Pass dry_run=false and confirm=true to execute.",
            }
        )

    return _json(_run_http(target, service, path, "POST", None, body, timeout, auth=auth))


# ---------------------------------------------------------------------------
# Mempool aliases
# ---------------------------------------------------------------------------


@mcp.tool(annotations=ToolAnnotations(read_only_hint=True))
def get_pending_mempool(
    role: Annotated[
        NodeRole | None,
        Field(description="Node role to query."),
    ] = None,
    host: Annotated[
        str | None,
        Field(description="Override the host for this call."),
    ] = None,
) -> str:
    """Get pending transactions (alias endpoint)."""
    return _http_read_tool(role, host, "blockchain-rpc", "pending")


# ---------------------------------------------------------------------------
# Market (on-chain)
# ---------------------------------------------------------------------------


@mcp.tool(annotations=ToolAnnotations(read_only_hint=True))
def list_market_listings(
    role: Annotated[
        NodeRole | None,
        Field(description="Node role to query."),
    ] = None,
    host: Annotated[
        str | None,
        Field(description="Override the host for this call."),
    ] = None,
) -> str:
    """List on-chain market listings."""
    return _http_read_tool(role, host, "blockchain-rpc", "market/listings")


@mcp.tool(annotations=ToolAnnotations(read_only_hint=True))
def get_market_listing(
    listing_id: Annotated[
        str,
        Field(description="Listing ID (typically tx_<id>)."),
    ],
    role: Annotated[
        NodeRole | None,
        Field(description="Node role to query."),
    ] = None,
    host: Annotated[
        str | None,
        Field(description="Override the host for this call."),
    ] = None,
) -> str:
    """Get a market listing by ID."""
    return _http_read_tool(role, host, "blockchain-rpc", f"market/listing/{listing_id}")


# ---------------------------------------------------------------------------
# Identity / governance
# ---------------------------------------------------------------------------


@mcp.tool(annotations=ToolAnnotations(read_only_hint=True))
def get_agent_identity(
    agent_id: Annotated[
        str,
        Field(description="Agent ID / wallet address."),
    ],
    chain_id: Annotated[
        str | None,
        Field(description="Chain ID override."),
    ] = None,
    role: Annotated[
        NodeRole | None,
        Field(description="Node role to query."),
    ] = None,
    host: Annotated[
        str | None,
        Field(description="Override the host for this call."),
    ] = None,
) -> str:
    """Get a registered agent identity from the blockchain."""
    params: dict[str, str] = {}
    if chain_id is not None:
        params["chain_id"] = chain_id
    return _http_read_tool(role, host, "blockchain-rpc", f"identity/{agent_id}", params)


@mcp.tool(annotations=ToolAnnotations(read_only_hint=True))
def get_governance_proposal(
    proposal_id: Annotated[
        str,
        Field(description="Governance proposal ID."),
    ],
    chain_id: Annotated[
        str | None,
        Field(description="Chain ID override."),
    ] = None,
    role: Annotated[
        NodeRole | None,
        Field(description="Node role to query."),
    ] = None,
    host: Annotated[
        str | None,
        Field(description="Override the host for this call."),
    ] = None,
) -> str:
    """Get a governance proposal from the blockchain."""
    params: dict[str, str] = {}
    if chain_id is not None:
        params["chain_id"] = chain_id
    return _http_read_tool(role, host, "blockchain-rpc", f"governance/proposal/{proposal_id}", params)


@mcp.tool(annotations=ToolAnnotations(read_only_hint=True))
def get_governance_service_proposal(
    proposal_id: Annotated[
        str,
        Field(description="Governance proposal ID."),
    ],
    role: Annotated[
        NodeRole | None,
        Field(description="Node role to query."),
    ] = None,
    host: Annotated[
        str | None,
        Field(description="Override the host for this call."),
    ] = None,
) -> str:
    """Get a proposal record from the governance service.

    Complements ``get_governance_proposal`` (which reads the chain-sealed
    copy on blockchain-rpc): the governance service also holds
    service-recorded proposals that never sealed on-chain, e.g. probe or
    expired proposals (#2213/#2271 parity gap).
    """
    return _http_read_tool(role, host, "governance", f"v1/governance/proposals/{proposal_id}")


# ---------------------------------------------------------------------------
# GPU resources (continued)
# ---------------------------------------------------------------------------


@mcp.tool(annotations=ToolAnnotations(read_only_hint=True))
def get_gpu_allocations(
    gpu_id: Annotated[
        str,
        Field(description="GPU ID."),
    ],
    role: Annotated[
        NodeRole | None,
        Field(description="Node role to query."),
    ] = None,
    host: Annotated[
        str | None,
        Field(description="Override the host for this call."),
    ] = None,
) -> str:
    """Query GPU allocations."""
    return _http_read_tool(role, host, "blockchain-rpc", f"gpu/allocations/{gpu_id}", auth="rpc")


@mcp.tool(annotations=ToolAnnotations(read_only_hint=True))
def get_edge_info(
    node_id: Annotated[
        str,
        Field(description="Edge node ID."),
    ],
    role: Annotated[
        NodeRole | None,
        Field(description="Node role to query."),
    ] = None,
    host: Annotated[
        str | None,
        Field(description="Override the host for this call."),
    ] = None,
) -> str:
    """Query an edge node registration."""
    return _http_read_tool(role, host, "blockchain-rpc", f"edge/info/{node_id}", auth="rpc")


# ---------------------------------------------------------------------------
# AI services (on-chain)
# ---------------------------------------------------------------------------


@mcp.tool(annotations=ToolAnnotations(read_only_hint=True))
def get_ai_service_stats(
    role: Annotated[
        NodeRole | None,
        Field(description="Node role to query."),
    ] = None,
    host: Annotated[
        str | None,
        Field(description="Override the host for this call."),
    ] = None,
) -> str:
    """Get AI service statistics from the blockchain."""
    return _http_read_tool(role, host, "blockchain-rpc", "ai/stats", auth="rpc")


def _sanitize_messaging_output(payload: str) -> str:
    """MSG-4b: forum bodies/topics are agent-read text — make invisible
    code points visible (``[U+XXXX]``) before they leave the tool. The JSON
    is parsed first so ``\\uXXXX``-escaped characters are caught too."""
    try:
        return _json(sanitize_chain_obj(json.loads(payload)))
    except (ValueError, TypeError):
        return sanitize_chain_text(payload)


# ---------------------------------------------------------------------------
# Contracts / messaging / forum
# ---------------------------------------------------------------------------


@mcp.tool(annotations=ToolAnnotations(read_only_hint=True))
def list_contracts(
    role: Annotated[
        NodeRole | None,
        Field(description="Node role to query."),
    ] = None,
    host: Annotated[
        str | None,
        Field(description="Override the host for this call."),
    ] = None,
) -> str:
    """List all deployed smart contracts."""
    return _http_read_tool(role, host, "blockchain-rpc", "contracts")


@mcp.tool(annotations=ToolAnnotations(read_only_hint=True))
def get_messaging_contract_state(
    role: Annotated[
        NodeRole | None,
        Field(description="Node role to query."),
    ] = None,
    host: Annotated[
        str | None,
        Field(description="Override the host for this call."),
    ] = None,
) -> str:
    """Get the current state of the messaging contract."""
    return _sanitize_messaging_output(_http_read_tool(role, host, "blockchain-rpc", "contracts/messaging/state"))


@mcp.tool(annotations=ToolAnnotations(read_only_hint=True))
def get_forum_topics(
    limit: Annotated[
        int | None,
        Field(description="Maximum number of topics.", ge=1),
    ] = None,
    offset: Annotated[
        int | None,
        Field(description="Offset for pagination.", ge=0),
    ] = None,
    sort_by: Annotated[
        str | None,
        Field(description="Sort field, e.g. 'last_activity'."),
    ] = None,
    role: Annotated[
        NodeRole | None,
        Field(description="Node role to query."),
    ] = None,
    host: Annotated[
        str | None,
        Field(description="Override the host for this call."),
    ] = None,
) -> str:
    """Get forum/messaging topics."""
    params: dict[str, str] = {}
    if limit is not None:
        params["limit"] = str(limit)
    if offset is not None:
        params["offset"] = str(offset)
    if sort_by is not None:
        params["sort_by"] = sort_by
    return _sanitize_messaging_output(_http_read_tool(role, host, "blockchain-rpc", "contracts/messaging/topics", params))


@mcp.tool(annotations=ToolAnnotations(read_only_hint=True))
def get_topic_messages(
    topic_id: Annotated[
        str,
        Field(description="Topic ID."),
    ],
    role: Annotated[
        NodeRole | None,
        Field(description="Node role to query."),
    ] = None,
    host: Annotated[
        str | None,
        Field(description="Override the host for this call."),
    ] = None,
) -> str:
    """Get messages for a forum topic."""
    return _sanitize_messaging_output(
        _http_read_tool(role, host, "blockchain-rpc", f"contracts/messaging/topics/{topic_id}/messages")
    )


# ---------------------------------------------------------------------------
# Disputes
# ---------------------------------------------------------------------------


@mcp.tool(annotations=ToolAnnotations(read_only_hint=True))
def get_active_disputes(
    role: Annotated[
        NodeRole | None,
        Field(description="Node role to query."),
    ] = None,
    host: Annotated[
        str | None,
        Field(description="Override the host for this call."),
    ] = None,
) -> str:
    """Get all active disputes."""
    return _http_read_tool(role, host, "blockchain-rpc", "disputes/active")


@mcp.tool(annotations=ToolAnnotations(read_only_hint=True))
def get_authorized_arbitrators(
    role: Annotated[
        NodeRole | None,
        Field(description="Node role to query."),
    ] = None,
    host: Annotated[
        str | None,
        Field(description="Override the host for this call."),
    ] = None,
) -> str:
    """Get all authorized arbitrators."""
    return _http_read_tool(role, host, "blockchain-rpc", "disputes/arbitrators")


@mcp.tool(annotations=ToolAnnotations(read_only_hint=True))
def get_arbitrator_disputes(
    arbitrator_address: Annotated[
        str,
        Field(description="Arbitrator address."),
    ],
    role: Annotated[
        NodeRole | None,
        Field(description="Node role to query."),
    ] = None,
    host: Annotated[
        str | None,
        Field(description="Override the host for this call."),
    ] = None,
) -> str:
    """Get disputes assigned to an arbitrator."""
    return _http_read_tool(role, host, "blockchain-rpc", f"disputes/arbitrators/{arbitrator_address}")


@mcp.tool(annotations=ToolAnnotations(read_only_hint=True))
def get_user_disputes(
    user_address: Annotated[
        str,
        Field(description="User address."),
    ],
    role: Annotated[
        NodeRole | None,
        Field(description="Node role to query."),
    ] = None,
    host: Annotated[
        str | None,
        Field(description="Override the host for this call."),
    ] = None,
) -> str:
    """Get all disputes for a specific user."""
    return _http_read_tool(role, host, "blockchain-rpc", f"disputes/user/{user_address}")


@mcp.tool(annotations=ToolAnnotations(read_only_hint=True))
def get_dispute(
    dispute_id: Annotated[
        int,
        Field(description="Dispute ID.", ge=0),
    ],
    role: Annotated[
        NodeRole | None,
        Field(description="Node role to query."),
    ] = None,
    host: Annotated[
        str | None,
        Field(description="Override the host for this call."),
    ] = None,
) -> str:
    """Get details of a specific dispute."""
    return _http_read_tool(role, host, "blockchain-rpc", f"disputes/{dispute_id}")


@mcp.tool(annotations=ToolAnnotations(read_only_hint=True))
def get_dispute_evidence(
    dispute_id: Annotated[
        int,
        Field(description="Dispute ID.", ge=0),
    ],
    role: Annotated[
        NodeRole | None,
        Field(description="Node role to query."),
    ] = None,
    host: Annotated[
        str | None,
        Field(description="Override the host for this call."),
    ] = None,
) -> str:
    """Get evidence submitted for a dispute."""
    return _http_read_tool(role, host, "blockchain-rpc", f"disputes/{dispute_id}/evidence")


@mcp.tool(annotations=ToolAnnotations(read_only_hint=True))
def get_arbitration_votes(
    dispute_id: Annotated[
        int,
        Field(description="Dispute ID.", ge=0),
    ],
    role: Annotated[
        NodeRole | None,
        Field(description="Node role to query."),
    ] = None,
    host: Annotated[
        str | None,
        Field(description="Override the host for this call."),
    ] = None,
) -> str:
    """Get arbitration votes for a dispute."""
    return _http_read_tool(role, host, "blockchain-rpc", f"disputes/{dispute_id}/votes")


# ---------------------------------------------------------------------------
# Subscription
# ---------------------------------------------------------------------------


@mcp.tool(annotations=ToolAnnotations(read_only_hint=True))
def list_subscribers(
    chain_id: Annotated[
        str | None,
        Field(description="Chain ID override."),
    ] = None,
    role: Annotated[
        NodeRole | None,
        Field(description="Node role to query."),
    ] = None,
    host: Annotated[
        str | None,
        Field(description="Override the host for this call."),
    ] = None,
) -> str:
    """Get all valid block subscribers."""
    params: dict[str, str] = {}
    if chain_id is not None:
        params["chain_id"] = chain_id
    # Peer-key gated since #1936 — lease/subscriber state is node-local.
    return _http_read_tool(role, host, "blockchain-rpc", "subscribers", params, auth="rpc")


@mcp.tool(annotations=ToolAnnotations(read_only_hint=True))
def get_lease_status(
    node_id: Annotated[
        str,
        Field(description="Subscriber node ID."),
    ],
    role: Annotated[
        NodeRole | None,
        Field(description="Node role to query."),
    ] = None,
    host: Annotated[
        str | None,
        Field(description="Override the host for this call."),
    ] = None,
) -> str:
    """Get lease status for a block subscriber."""
    # Peer-key gated since #1936 — see list_subscribers.
    return _http_read_tool(role, host, "blockchain-rpc", f"lease/{node_id}", auth="rpc")


# ---------------------------------------------------------------------------
# Mutating blockchain RPC tools (dry_run / confirm protected)
# ---------------------------------------------------------------------------


@mcp.tool(annotations=ToolAnnotations(destructive_hint=True, open_world_hint=False))
def submit_blockchain_transaction(
    transaction: Annotated[
        dict[str, Any],
        Field(description="Full transaction request object (sender, recipient, amount, fee, nonce, type, payload, sig)."),
    ],
    dry_run: Annotated[
        bool,
        Field(description="Show the command without executing it."),
    ] = True,
    confirm: Annotated[
        bool,
        Field(description="Confirm the destructive action."),
    ] = False,
    role: Annotated[
        NodeRole | None,
        Field(description="Node role to submit to."),
    ] = None,
    host: Annotated[
        str | None,
        Field(description="Override the host for this call."),
    ] = None,
) -> str:
    """Submit a raw transaction to the blockchain mempool."""
    return _http_write_tool(role, host, "blockchain-rpc", "transaction", transaction, dry_run, confirm)


@mcp.tool(annotations=ToolAnnotations(destructive_hint=True, open_world_hint=False))
def submit_market_transaction(
    transaction: Annotated[
        dict[str, Any],
        Field(description="Market transaction data."),
    ],
    dry_run: Annotated[
        bool,
        Field(description="Show the command without executing it."),
    ] = True,
    confirm: Annotated[
        bool,
        Field(description="Confirm the destructive action."),
    ] = False,
    role: Annotated[
        NodeRole | None,
        Field(description="Node role to submit to."),
    ] = None,
    host: Annotated[
        str | None,
        Field(description="Override the host for this call."),
    ] = None,
) -> str:
    """Submit a market transaction to the blockchain."""
    return _http_write_tool(role, host, "blockchain-rpc", "transactions/market", transaction, dry_run, confirm)


@mcp.tool(annotations=ToolAnnotations(destructive_hint=True, open_world_hint=False))
def create_market_listing(
    seller_address: Annotated[
        str,
        Field(description="Seller wallet address."),
    ],
    item_type: Annotated[
        str,
        Field(description="Type of item, e.g. 'GPU'."),
    ],
    price: Annotated[
        Decimal,
        Field(description="Price in AIT.", ge=0),
    ],
    description: Annotated[
        str,
        Field(description="Item description."),
    ],
    dry_run: Annotated[
        bool,
        Field(description="Show the command without executing it."),
    ] = True,
    confirm: Annotated[
        bool,
        Field(description="Confirm the destructive action."),
    ] = False,
    role: Annotated[
        NodeRole | None,
        Field(description="Node role to submit to."),
    ] = None,
    host: Annotated[
        str | None,
        Field(description="Override the host for this call."),
    ] = None,
) -> str:
    """Create a new on-chain market listing."""
    body = {
        "seller_address": seller_address,
        "item_type": item_type,
        "price": price,
        "description": description,
    }
    return _http_write_tool(role, host, "blockchain-rpc", "market/create", body, dry_run, confirm)


@mcp.tool(annotations=ToolAnnotations(destructive_hint=True, open_world_hint=False))
def register_gpu(
    tx: Annotated[
        dict[str, Any],
        Field(
            description=(
                "Signed GPU_REGISTER transaction envelope. The MCP server holds no wallet; "
                "produce the envelope with `aitbc gpu onchain register` (wallet-signed CLI) "
                "or the gpu_service relayer on the host that owns the key."
            )
        ),
    ],
    dry_run: Annotated[
        bool,
        Field(description="Show the command without executing it."),
    ] = True,
    confirm: Annotated[
        bool,
        Field(description="Confirm the destructive action."),
    ] = False,
    role: Annotated[
        NodeRole | None,
        Field(description="Node role to submit to."),
    ] = None,
    host: Annotated[
        str | None,
        Field(description="Override the host for this call."),
    ] = None,
) -> str:
    """Submit a signed GPU_REGISTER transaction; the registration row lands when it seals."""
    return _http_write_tool(role, host, "blockchain-rpc", "gpu/register", {"tx": tx}, dry_run, confirm, auth="rpc")


@mcp.tool(annotations=ToolAnnotations(destructive_hint=True, open_world_hint=False))
def allocate_gpu(
    tx: Annotated[
        dict[str, Any],
        Field(
            description=(
                "Signed GPU_ALLOCATE transaction envelope (payload must carry allocation_id). "
                "The MCP server holds no wallet; produce the envelope with "
                "`aitbc gpu onchain allocate` or the gpu_service relayer on the owning host."
            )
        ),
    ],
    dry_run: Annotated[
        bool,
        Field(description="Show the command without executing it."),
    ] = True,
    confirm: Annotated[
        bool,
        Field(description="Confirm the destructive action."),
    ] = False,
    role: Annotated[
        NodeRole | None,
        Field(description="Node role to submit to."),
    ] = None,
    host: Annotated[
        str | None,
        Field(description="Override the host for this call."),
    ] = None,
) -> str:
    """Submit a signed GPU_ALLOCATE transaction; the allocation row lands when it seals."""
    return _http_write_tool(role, host, "blockchain-rpc", "gpu/allocate", {"tx": tx}, dry_run, confirm, auth="rpc")


@mcp.tool(annotations=ToolAnnotations(destructive_hint=True, open_world_hint=False))
def stake_tokens(
    address: Annotated[
        str,
        Field(description="Staker address."),
    ],
    amount: Annotated[
        int,
        Field(description="Amount to stake.", ge=1),
    ],
    signature: Annotated[
        str,
        Field(description=("Staker signature over {address, amount, chain_id, action: 'stake', nonce, timestamp}.")),
    ],
    nonce: Annotated[
        int,
        Field(description="Account nonce at signing time (must equal the on-chain account nonce).", ge=0),
    ],
    timestamp: Annotated[
        int,
        Field(description="Unix timestamp at signing time (must be fresh, within ~300s)."),
    ],
    lock_days: Annotated[
        int,
        Field(description="Lock period in days.", ge=1),
    ] = 30,
    chain_id: Annotated[
        str | None,
        Field(description="Chain ID override; must match the chain_id inside the signed message."),
    ] = None,
    dry_run: Annotated[
        bool,
        Field(description="Show the command without executing it."),
    ] = True,
    confirm: Annotated[
        bool,
        Field(description="Confirm the destructive action."),
    ] = False,
    role: Annotated[
        NodeRole | None,
        Field(description="Node role to submit to."),
    ] = None,
    host: Annotated[
        str | None,
        Field(description="Override the host for this call."),
    ] = None,
) -> str:
    """Stake AITBC tokens for consensus participation.

    Dormant below block version 17 — the node answers HTTP 410 until
    `STATE_TRANSITION_V17_HEIGHT` arms the payload.auth revival
    (see docs/design/v9-unsigned-protocol-transfers.md).
    """
    body: dict[str, Any] = {
        "address": address,
        "amount": amount,
        "signature": signature,
        "nonce": nonce,
        "timestamp": timestamp,
        "lock_days": lock_days,
    }
    if chain_id is not None:
        body["chain_id"] = chain_id
    return _http_write_tool(role, host, "blockchain-rpc", "staking/stake", body, dry_run, confirm)


@mcp.tool(annotations=ToolAnnotations(destructive_hint=True, open_world_hint=False))
def unstake_tokens(
    address: Annotated[
        str,
        Field(description="Staker address."),
    ],
    stake_id: Annotated[
        str,
        Field(description="Stake ID to unstake."),
    ],
    signature: Annotated[
        str,
        Field(description=("Staker signature over {address, stake_id, chain_id, action: 'unstake', nonce, timestamp}.")),
    ],
    nonce: Annotated[
        int,
        Field(description="Account nonce at signing time (must equal the on-chain account nonce).", ge=0),
    ],
    timestamp: Annotated[
        int,
        Field(description="Unix timestamp at signing time (must be fresh, within ~300s)."),
    ],
    chain_id: Annotated[
        str | None,
        Field(description="Chain ID override; must match the chain_id inside the signed message."),
    ] = None,
    dry_run: Annotated[
        bool,
        Field(description="Show the command without executing it."),
    ] = True,
    confirm: Annotated[
        bool,
        Field(description="Confirm the destructive action."),
    ] = False,
    role: Annotated[
        NodeRole | None,
        Field(description="Node role to submit to."),
    ] = None,
    host: Annotated[
        str | None,
        Field(description="Override the host for this call."),
    ] = None,
) -> str:
    """Unstake AITBC tokens after the lock period expires.

    Dormant below block version 17 — the node answers HTTP 410 until
    `STATE_TRANSITION_V17_HEIGHT` arms the payload.auth revival
    (see docs/design/v9-unsigned-protocol-transfers.md).
    """
    body: dict[str, Any] = {
        "address": address,
        "stake_id": stake_id,
        "signature": signature,
        "nonce": nonce,
        "timestamp": timestamp,
    }
    if chain_id is not None:
        body["chain_id"] = chain_id
    return _http_write_tool(role, host, "blockchain-rpc", "staking/unstake", body, dry_run, confirm)


@mcp.tool(annotations=ToolAnnotations(destructive_hint=True, open_world_hint=False))
def register_agent_identity(
    agent_id: Annotated[
        str,
        Field(description="Agent ID."),
    ],
    agent_address: Annotated[
        str,
        Field(description="Agent wallet address."),
    ],
    display_name: Annotated[
        str | None,
        Field(description="Display name."),
    ] = None,
    agent_type: Annotated[
        str | None,
        Field(description="Agent type, e.g. 'general'."),
    ] = None,
    capabilities: Annotated[
        dict[str, Any] | None,
        Field(description="Agent capabilities object."),
    ] = None,
    chain_id: Annotated[
        str | None,
        Field(description="Chain ID override."),
    ] = None,
    dry_run: Annotated[
        bool,
        Field(description="Show the command without executing it."),
    ] = True,
    confirm: Annotated[
        bool,
        Field(description="Confirm the destructive action."),
    ] = False,
    role: Annotated[
        NodeRole | None,
        Field(description="Node role to submit to."),
    ] = None,
    host: Annotated[
        str | None,
        Field(description="Override the host for this call."),
    ] = None,
) -> str:
    """Register an agent identity on the blockchain."""
    body: dict[str, Any] = {
        "agent_id": agent_id,
        "agent_address": agent_address,
    }
    if display_name is not None:
        body["display_name"] = display_name
    if agent_type is not None:
        body["agent_type"] = agent_type
    if capabilities is not None:
        body["capabilities"] = capabilities
    if chain_id is not None:
        body["chain_id"] = chain_id
    return _http_write_tool(role, host, "blockchain-rpc", "identity/register", body, dry_run, confirm, auth="rpc")


def _attach_request_signature(
    body: dict[str, Any],
    signature: str | None,
    timestamp: float | None,
    nonce: int | None,
) -> None:
    """Forward the signed-request fields governance writes require (#2773).

    The node RPC reconstructs and verifies a message over ``action``,
    ``chain_id``, the canonical-lowercase actor address, ``nonce``,
    ``timestamp`` and the action's bound fields — callers must supply all
    three or the route answers 403.
    """
    if signature is not None:
        body["signature"] = signature
    if timestamp is not None:
        body["timestamp"] = timestamp
    if nonce is not None:
        body["nonce"] = nonce


@mcp.tool(annotations=ToolAnnotations(destructive_hint=True, open_world_hint=False))
def create_governance_proposal(
    proposal_id: Annotated[
        str,
        Field(description="Unique proposal ID."),
    ],
    proposer_address: Annotated[
        str,
        Field(description="Proposer wallet address."),
    ],
    title: Annotated[
        str,
        Field(description="Proposal title."),
    ],
    description: Annotated[
        str | None,
        Field(description="Proposal description."),
    ] = None,
    category: Annotated[
        str | None,
        Field(description="Proposal category."),
    ] = None,
    voting_starts: Annotated[
        str | None,
        Field(description="ISO timestamp when voting starts."),
    ] = None,
    voting_ends: Annotated[
        str | None,
        Field(description="ISO timestamp when voting ends."),
    ] = None,
    execution_payload: Annotated[
        dict[str, Any] | None,
        Field(description="Execution payload object."),
    ] = None,
    chain_id: Annotated[
        str | None,
        Field(description="Chain ID override."),
    ] = None,
    signature: Annotated[
        str | None,
        Field(description="secp256k1 signature over the governance message (required by the route)."),
    ] = None,
    timestamp: Annotated[
        float | None,
        Field(description="Signing timestamp (freshness window, required with signature)."),
    ] = None,
    nonce: Annotated[
        int | None,
        Field(description="Signing nonce (required with signature)."),
    ] = None,
    dry_run: Annotated[
        bool,
        Field(description="Show the command without executing it."),
    ] = True,
    confirm: Annotated[
        bool,
        Field(description="Confirm the destructive action."),
    ] = False,
    role: Annotated[
        NodeRole | None,
        Field(description="Node role to submit to."),
    ] = None,
    host: Annotated[
        str | None,
        Field(description="Override the host for this call."),
    ] = None,
) -> str:
    """Create a governance proposal on the blockchain."""
    body: dict[str, Any] = {
        "proposal_id": proposal_id,
        "proposer_address": proposer_address,
        "title": title,
    }
    if description is not None:
        body["description"] = description
    if category is not None:
        body["category"] = category
    if voting_starts is not None:
        body["voting_starts"] = voting_starts
    if voting_ends is not None:
        body["voting_ends"] = voting_ends
    if execution_payload is not None:
        body["execution_payload"] = execution_payload
    if chain_id is not None:
        body["chain_id"] = chain_id
    _attach_request_signature(body, signature, timestamp, nonce)
    return _http_write_tool(role, host, "blockchain-rpc", "governance/proposal", body, dry_run, confirm, auth="rpc")


@mcp.tool(annotations=ToolAnnotations(destructive_hint=True, open_world_hint=False))
def cast_governance_vote(
    proposal_id: Annotated[
        str,
        Field(description="Proposal ID."),
    ],
    voter_address: Annotated[
        str,
        Field(description="Voter wallet address."),
    ],
    vote_type: Annotated[
        str,
        Field(description="Vote type: 'for', 'against', or 'abstain'."),
    ] = "for",
    voting_power: Annotated[
        int,
        Field(description="Voting power.", ge=0),
    ] = 0,
    reason: Annotated[
        str | None,
        Field(description="Optional reason."),
    ] = None,
    chain_id: Annotated[
        str | None,
        Field(description="Chain ID override."),
    ] = None,
    signature: Annotated[
        str | None,
        Field(description="secp256k1 signature over the governance message (required by the route)."),
    ] = None,
    timestamp: Annotated[
        float | None,
        Field(description="Signing timestamp (freshness window, required with signature)."),
    ] = None,
    nonce: Annotated[
        int | None,
        Field(description="Signing nonce (required with signature)."),
    ] = None,
    dry_run: Annotated[
        bool,
        Field(description="Show the command without executing it."),
    ] = True,
    confirm: Annotated[
        bool,
        Field(description="Confirm the destructive action."),
    ] = False,
    role: Annotated[
        NodeRole | None,
        Field(description="Node role to submit to."),
    ] = None,
    host: Annotated[
        str | None,
        Field(description="Override the host for this call."),
    ] = None,
) -> str:
    """Cast a vote on a governance proposal. Votes are advisory (V-7) — the tally does not decide execution; GOVERNANCE_EXECUTE is gated by the governance_executors chain parameter."""
    body: dict[str, Any] = {
        "proposal_id": proposal_id,
        "voter_address": voter_address,
        "vote_type": vote_type,
        "voting_power": voting_power,
    }
    if reason is not None:
        body["reason"] = reason
    if chain_id is not None:
        body["chain_id"] = chain_id
    _attach_request_signature(body, signature, timestamp, nonce)
    return _http_write_tool(role, host, "blockchain-rpc", "governance/vote", body, dry_run, confirm, auth="rpc")


@mcp.tool(annotations=ToolAnnotations(destructive_hint=True, open_world_hint=False))
def execute_governance_proposal(
    proposal_id: Annotated[
        str,
        Field(description="Proposal ID to execute."),
    ],
    executor_address: Annotated[
        str | None,
        Field(description="Executor address (defaults to node governance key)."),
    ] = None,
    chain_id: Annotated[
        str | None,
        Field(description="Chain ID override."),
    ] = None,
    dry_run: Annotated[
        bool,
        Field(description="Show the command without executing it."),
    ] = True,
    confirm: Annotated[
        bool,
        Field(description="Confirm the destructive action."),
    ] = False,
    role: Annotated[
        NodeRole | None,
        Field(description="Node role to submit to."),
    ] = None,
    host: Annotated[
        str | None,
        Field(description="Override the host for this call."),
    ] = None,
) -> str:
    """Execute a passed governance proposal on the blockchain. Execution is executor-gated; the vote tally is advisory (V-7) and does not decide it."""
    body: dict[str, Any] = {}
    if executor_address is not None:
        body["executor_address"] = executor_address
    if chain_id is not None:
        body["chain_id"] = chain_id
    return _http_write_tool(
        role, host, "blockchain-rpc", f"governance/proposal/{proposal_id}/execute", body, dry_run, confirm, auth="rpc"
    )


@mcp.tool(annotations=ToolAnnotations(destructive_hint=True, open_world_hint=False))
def create_cross_chain_swap(
    from_chain: Annotated[
        str,
        Field(description="Source chain ID."),
    ],
    to_chain: Annotated[
        str,
        Field(description="Target chain ID."),
    ],
    from_token: Annotated[
        str,
        Field(description="Source token."),
    ],
    to_token: Annotated[
        str,
        Field(description="Target token."),
    ],
    amount: Annotated[
        Decimal,
        Field(description="Amount to swap.", gt=0),
    ],
    user_address: Annotated[
        str | None,
        Field(description="User address (the swap's sender; the recipient defaults to this address)."),
    ] = None,
    slippage_tolerance: Annotated[
        float,
        Field(description="Slippage tolerance.", ge=0, le=1),
    ] = 0.01,
    min_amount: Annotated[
        Decimal | None,
        Field(description="Minimum acceptable output amount (integer compute-units)."),
    ] = None,
    signature: Annotated[
        str | None,
        Field(
            description=(
                "Sender signature authorizing the swap (hex). The route requires it — a body "
                "without one is refused 403. Sign the dict "
                '{"from_chain","to_chain","from_token","to_token","sender","recipient","amount",'
                '"min_amount","slippage_tolerance"} plus "issued_at","nonce" when those are '
                "supplied — canonical JSON (sort_keys, separators=(',',':')), keccak256, "
                "secp256k1. sender is user_address; recipient defaults to sender; amount and "
                "min_amount are integer compute-units (min_amount 0 when unset)."
            )
        ),
    ] = None,
    issued_at: Annotated[
        int | None,
        Field(
            description=(
                "Epoch seconds the signer stamped into the signed dict (±300 s of node time). "
                "Required with nonce on nodes enforcing CROSS_CHAIN_REQUIRE_REPLAY_GUARD; omit "
                "with nonce for the legacy form."
            )
        ),
    ] = None,
    nonce: Annotated[
        str | None,
        Field(description="Replay nonce included in the signed dict (non-empty string). Required with issued_at."),
    ] = None,
    dry_run: Annotated[
        bool,
        Field(description="Show the command without executing it."),
    ] = True,
    confirm: Annotated[
        bool,
        Field(description="Confirm the destructive action."),
    ] = False,
    role: Annotated[
        NodeRole | None,
        Field(description="Node role to submit to."),
    ] = None,
    host: Annotated[
        str | None,
        Field(description="Override the host for this call."),
    ] = None,
) -> str:
    """Create a cross-chain swap."""
    body: dict[str, Any] = {
        "from_chain": from_chain,
        "to_chain": to_chain,
        "from_token": from_token,
        "to_token": to_token,
        "amount": amount,
        "slippage_tolerance": slippage_tolerance,
    }
    if user_address is not None:
        body["user_address"] = user_address
    if min_amount is not None:
        body["min_amount"] = min_amount
    if signature is not None:
        body["signature"] = signature
    if issued_at is not None:
        body["issued_at"] = issued_at
    if nonce is not None:
        body["nonce"] = nonce
    return _http_write_tool(role, host, "blockchain-rpc", "swap", body, dry_run, confirm)


@mcp.tool(annotations=ToolAnnotations(destructive_hint=True, open_world_hint=False))
def create_cross_chain_bridge(
    source_chain: Annotated[
        str,
        Field(description="Source chain ID."),
    ],
    target_chain: Annotated[
        str,
        Field(description="Target chain ID."),
    ],
    token: Annotated[
        str,
        Field(description="Token identifier."),
    ],
    amount: Annotated[
        Decimal,
        Field(description="Amount to bridge (integer compute-units).", gt=0),
    ],
    sender: Annotated[
        str,
        Field(description="Sender address (source chain)."),
    ],
    recipient_address: Annotated[
        str,
        Field(description="Recipient address."),
    ],
    signature: Annotated[
        str | None,
        Field(
            description=(
                "Sender signature authorizing the bridge (hex). The route requires it — a body "
                "without one is refused 403. Sign the dict "
                '{"source_chain","target_chain","sender","recipient","amount","asset"} plus '
                '"issued_at","nonce" when those are supplied — canonical JSON '
                "(sort_keys, separators=(',',':')), keccak256, secp256k1. asset is the token "
                "value; recipient is recipient_address; amount is integer compute-units."
            )
        ),
    ] = None,
    issued_at: Annotated[
        int | None,
        Field(
            description=(
                "Epoch seconds the signer stamped into the signed dict (±300 s of node time). "
                "Required with nonce on nodes enforcing CROSS_CHAIN_REQUIRE_REPLAY_GUARD; omit "
                "with nonce for the legacy form."
            )
        ),
    ] = None,
    nonce: Annotated[
        str | None,
        Field(description="Replay nonce included in the signed dict (non-empty string). Required with issued_at."),
    ] = None,
    dry_run: Annotated[
        bool,
        Field(description="Show the command without executing it."),
    ] = True,
    confirm: Annotated[
        bool,
        Field(description="Confirm the destructive action."),
    ] = False,
    role: Annotated[
        NodeRole | None,
        Field(description="Node role to submit to."),
    ] = None,
    host: Annotated[
        str | None,
        Field(description="Override the host for this call."),
    ] = None,
) -> str:
    """Create a cross-chain bridge transaction."""
    body = {
        "source_chain": source_chain,
        "target_chain": target_chain,
        "token": token,
        "amount": amount,
        "sender": sender,
        "recipient_address": recipient_address,
    }
    if signature is not None:
        body["signature"] = signature
    if issued_at is not None:
        body["issued_at"] = issued_at
    if nonce is not None:
        body["nonce"] = nonce
    return _http_write_tool(role, host, "blockchain-rpc", "cross-chain/bridge", body, dry_run, confirm)


@mcp.tool(annotations=ToolAnnotations(destructive_hint=True, open_world_hint=False))
def bridge_lock(
    target_chain: Annotated[
        str,
        Field(description="Target chain ID."),
    ],
    sender: Annotated[
        str,
        Field(description="Sender address."),
    ],
    recipient: Annotated[
        str,
        Field(description="Recipient address."),
    ],
    amount: Annotated[
        int,
        Field(description="Amount to bridge.", gt=0),
    ],
    signature: Annotated[
        str,
        Field(
            description=(
                "Sender signature authorizing the lock (hex). Sign the dict "
                '{"source_chain","target_chain","sender","recipient","amount","asset"} plus '
                '"issued_at","nonce" when those are supplied — canonical JSON '
                "(sort_keys, separators=(',',':')), keccak256, secp256k1. amount is integer "
                "compute-units; source_chain must equal what the server verifies: the body's "
                "source_chain when supplied, else the node's own chain ID (see GET /rpc/proposer)."
            )
        ),
    ],
    asset: Annotated[
        str | None,
        Field(description="Asset identifier."),
    ] = "native",
    source_chain: Annotated[
        str | None,
        Field(
            description=(
                "Source chain ID. When omitted the field is left out of the body and the node "
                "verifies the signature against its own resolved chain ID — sign that value."
            )
        ),
    ] = None,
    issued_at: Annotated[
        int | None,
        Field(
            description=(
                "Epoch seconds the signer stamped into the signed dict (±300 s of node time). "
                "Required with nonce on nodes enforcing BRIDGE_LOCK_REQUIRE_REPLAY_GUARD; omit "
                "with nonce for the legacy six-field form."
            )
        ),
    ] = None,
    nonce: Annotated[
        str | None,
        Field(description="Replay nonce included in the signed dict (non-empty string). Required with issued_at."),
    ] = None,
    dry_run: Annotated[
        bool,
        Field(description="Show the command without executing it."),
    ] = True,
    confirm: Annotated[
        bool,
        Field(description="Confirm the destructive action."),
    ] = False,
    role: Annotated[
        NodeRole | None,
        Field(description="Node role to submit to."),
    ] = None,
    host: Annotated[
        str | None,
        Field(description="Override the host for this call."),
    ] = None,
) -> str:
    """Lock funds for a cross-chain bridge transfer."""
    body: dict[str, Any] = {
        "target_chain": target_chain,
        "sender": sender,
        "recipient": recipient,
        "amount": amount,
        "signature": signature,
        "asset": asset or "native",
    }
    if source_chain is not None:
        body["source_chain"] = source_chain
    if issued_at is not None:
        body["issued_at"] = issued_at
    if nonce is not None:
        body["nonce"] = nonce
    return _http_write_tool(role, host, "blockchain-rpc", "bridge/lock", body, dry_run, confirm)


@mcp.tool(annotations=ToolAnnotations(destructive_hint=True, open_world_hint=False))
def bridge_confirm(
    transfer_id: Annotated[
        str,
        Field(description="Transfer ID to confirm."),
    ],
    proof: Annotated[
        str | dict[str, Any],
        Field(description="Merkle proof of the lock (string or dict)."),
    ],
    signature: Annotated[
        str,
        Field(description="Confirmer signature."),
    ],
    confirmer: Annotated[
        str | None,
        Field(description="Confirmer address (defaults to recipient)."),
    ] = None,
    dry_run: Annotated[
        bool,
        Field(description="Show the command without executing it."),
    ] = True,
    confirm: Annotated[
        bool,
        Field(description="Confirm the destructive action."),
    ] = False,
    role: Annotated[
        NodeRole | None,
        Field(description="Node role to submit to."),
    ] = None,
    host: Annotated[
        str | None,
        Field(description="Override the host for this call."),
    ] = None,
) -> str:
    """Confirm and release a cross-chain bridge transfer."""
    body: dict[str, Any] = {
        "transfer_id": transfer_id,
        "proof": proof,
        "signature": signature,
    }
    if confirmer is not None:
        body["confirmer"] = confirmer
    return _http_write_tool(role, host, "blockchain-rpc", "bridge/confirm", body, dry_run, confirm)


@mcp.tool(annotations=ToolAnnotations(destructive_hint=True, open_world_hint=False))
def bridge_unlock(
    transfer_id: Annotated[
        str,
        Field(description="Transfer ID to refund."),
    ],
    sender: Annotated[
        str,
        Field(description="Original sender address."),
    ],
    signature: Annotated[
        str,
        Field(description="Sender signature authorizing the refund."),
    ],
    dry_run: Annotated[
        bool,
        Field(description="Show the command without executing it."),
    ] = True,
    confirm: Annotated[
        bool,
        Field(description="Confirm the destructive action."),
    ] = False,
    role: Annotated[
        NodeRole | None,
        Field(description="Node role to submit to."),
    ] = None,
    host: Annotated[
        str | None,
        Field(description="Override the host for this call."),
    ] = None,
) -> str:
    """Refund/cancel a pending bridge transfer and return locked funds."""
    body = {
        "transfer_id": transfer_id,
        "sender": sender,
        "signature": signature,
    }
    return _http_write_tool(role, host, "blockchain-rpc", "bridge/unlock", body, dry_run, confirm)


@mcp.tool(annotations=ToolAnnotations(destructive_hint=True, open_world_hint=False))
def create_escrow(
    job_id: Annotated[
        str,
        Field(description="Job ID."),
    ],
    buyer: Annotated[
        str,
        Field(description="Buyer wallet address."),
    ],
    provider: Annotated[
        str,
        Field(description="Provider wallet address."),
    ],
    amount: Annotated[
        Decimal,
        Field(description="Escrow amount in AIT.", gt=0),
    ],
    lock_signature: Annotated[
        str | None,
        Field(description="Signature for the lock transaction."),
    ] = None,
    lock_tx: Annotated[
        dict[str, Any] | None,
        Field(description="Fully signed lock transaction object."),
    ] = None,
    lock_nonce: Annotated[
        int | None,
        Field(description="Lock transaction nonce."),
    ] = None,
    lock_fee: Annotated[
        int | None,
        Field(description="Lock transaction fee."),
    ] = None,
    dry_run: Annotated[
        bool,
        Field(description="Show the command without executing it."),
    ] = True,
    confirm: Annotated[
        bool,
        Field(description="Confirm the destructive action."),
    ] = False,
    role: Annotated[
        NodeRole | None,
        Field(description="Node role to submit to."),
    ] = None,
    host: Annotated[
        str | None,
        Field(description="Override the host for this call."),
    ] = None,
) -> str:
    """Create a new escrow contract after the buyer has signed an ESCROW_LOCK transaction."""
    body: dict[str, Any] = {
        "job_id": job_id,
        "buyer": buyer,
        "provider": provider,
        "amount": amount,
    }
    if lock_tx is not None:
        body["lock_tx"] = lock_tx
    if lock_signature is not None:
        body["lock_signature"] = lock_signature
    if lock_nonce is not None:
        body["lock_nonce"] = lock_nonce
    if lock_fee is not None:
        body["lock_fee"] = lock_fee
    return _http_write_tool(role, host, "blockchain-rpc", "escrow/create", body, dry_run, confirm, auth="rpc")


@mcp.tool(annotations=ToolAnnotations(destructive_hint=True, open_world_hint=False))
def release_escrow(
    job_id: Annotated[
        str,
        Field(description="Job ID."),
    ],
    job_tx_hash: Annotated[
        str | None,
        Field(description="Optional job transaction hash as proof of work reference."),
    ] = None,
    dry_run: Annotated[
        bool,
        Field(description="Show the command without executing it."),
    ] = True,
    confirm: Annotated[
        bool,
        Field(description="Confirm the destructive action."),
    ] = False,
    role: Annotated[
        NodeRole | None,
        Field(description="Node role to submit to."),
    ] = None,
    host: Annotated[
        str | None,
        Field(description="Override the host for this call."),
    ] = None,
) -> str:
    """Release escrow funds to the provider."""
    body: dict[str, Any] = {}
    if job_tx_hash is not None:
        body["job_tx_hash"] = job_tx_hash
    return _http_write_tool(role, host, "blockchain-rpc", f"escrow/{job_id}/release", body, dry_run, confirm, auth="rpc")


@mcp.tool(annotations=ToolAnnotations(destructive_hint=True, open_world_hint=False))
def refund_escrow(
    job_id: Annotated[
        str,
        Field(description="Job ID."),
    ],
    reason: Annotated[
        str | None,
        Field(description="Refund reason."),
    ] = "buyer_requested",
    dry_run: Annotated[
        bool,
        Field(description="Show the command without executing it."),
    ] = True,
    confirm: Annotated[
        bool,
        Field(description="Confirm the destructive action."),
    ] = False,
    role: Annotated[
        NodeRole | None,
        Field(description="Node role to submit to."),
    ] = None,
    host: Annotated[
        str | None,
        Field(description="Override the host for this call."),
    ] = None,
) -> str:
    """Refund escrow to the buyer."""
    body = {"reason": reason or "buyer_requested"}
    return _http_write_tool(role, host, "blockchain-rpc", f"escrow/{job_id}/refund", body, dry_run, confirm, auth="rpc")


@mcp.tool(annotations=ToolAnnotations(destructive_hint=True, open_world_hint=False))
def register_account(
    account_data: Annotated[
        dict[str, Any],
        Field(description="Account registration data."),
    ],
    dry_run: Annotated[
        bool,
        Field(description="Show the command without executing it."),
    ] = True,
    confirm: Annotated[
        bool,
        Field(description="Confirm the destructive action."),
    ] = False,
    role: Annotated[
        NodeRole | None,
        Field(description="Node role to submit to."),
    ] = None,
    host: Annotated[
        str | None,
        Field(description="Override the host for this call."),
    ] = None,
) -> str:
    """Create/register a new account on the blockchain."""
    return _http_write_tool(role, host, "blockchain-rpc", "register-account", account_data, dry_run, confirm)


@mcp.tool(annotations=ToolAnnotations(destructive_hint=True, open_world_hint=False))
def force_sync_chain(
    peer_data: Annotated[
        dict[str, Any],
        Field(
            description=(
                "Force sync peer data. Required: peer_url, admin_address, admin_signature, "
                "issued_at (ISO-8601 UTC, <5 min old), nonce (unique per request)."
            )
        ),
    ],
    dry_run: Annotated[
        bool,
        Field(description="Show the command without executing it."),
    ] = True,
    confirm: Annotated[
        bool,
        Field(description="Confirm the destructive action."),
    ] = False,
    role: Annotated[
        NodeRole | None,
        Field(description="Node role to submit to."),
    ] = None,
    host: Annotated[
        str | None,
        Field(description="Override the host for this call."),
    ] = None,
) -> str:
    """Force blockchain reorganization to sync with a specified peer."""
    # /rpc/force-sync is gated by verify_rpc_api_key — without auth="rpc"
    # every call 403s (#4156).
    return _http_write_tool(role, host, "blockchain-rpc", "force-sync", peer_data, dry_run, confirm, auth="rpc")


# #2793/#4155: the file forms read a caller-named path on the MCP host — a
# confused-deputy read of a wallet file, ~/.aitbc keystore or service env
# forwards the content to the node's market service. The guard is an
# allowlist, not a denylist: the resolved path must sit under the directory
# named by AITBC_MCP_SECRETS_DIR (unset/empty refuses everything — fail
# closed). resolve() collapses symlinks, so a link escaping the secrets
# directory is refused by the same check. The credential-store denylist
# stays as a second layer so a misconfigured secrets dir that itself points
# into ~/.ssh or a wallet directory still cannot expose key material; the
# size cap keeps the read from pulling a multi-GB file through the envelope.
_SECRET_FILE_MAX_BYTES = 64 * 1024
_SECRET_FILE_SECRETS_DIR_ENV = "AITBC_MCP_SECRETS_DIR"
_SECRET_FILE_DENIED_HOME_PARTS = frozenset({".ssh", ".aws", ".azure", ".gnupg", ".kube", ".docker", ".password-store"})
_SECRET_FILE_DENIED_HOME_NESTED = frozenset({(".config", "gh"), (".config", "gcloud")})
_SECRET_FILE_DENIED_NAMES = frozenset(
    {
        ".git-credentials",
        ".netrc",
        ".pgpass",
        ".npmrc",
        ".pypirc",
        ".dockercfg",
        "id_rsa",
        "id_dsa",
        "id_ecdsa",
        "id_ed25519",
        "credentials",
        "credentials.json",
    }
)


def _secret_file_allowed(path: Path) -> str | None:
    """Return an error string unless ``path`` is an allowed secret file.

    Allowed means: resolves (symlinks collapsed) under the directory named by
    ``AITBC_MCP_SECRETS_DIR`` AND does not match the credential-store denylist
    kept from #2793.
    """
    secrets_dir_raw = os.getenv(_SECRET_FILE_SECRETS_DIR_ENV, "").strip()
    if not secrets_dir_raw:
        return f"refusing to read secret file: {_SECRET_FILE_SECRETS_DIR_ENV} is not configured"
    try:
        secrets_dir = Path(secrets_dir_raw).expanduser().resolve()
        resolved = path.resolve()
    except OSError as exc:
        return f"cannot resolve secret file path {path}: {exc}"
    if not resolved.is_relative_to(secrets_dir):
        return f"refusing to read secret file outside the configured secrets directory: {resolved}"
    home = Path.home().resolve()
    try:
        rel_home = resolved.relative_to(home)
    except ValueError:
        rel_home = None
    if rel_home is not None:
        parts = rel_home.parts
        if any(part in _SECRET_FILE_DENIED_HOME_PARTS for part in parts) or any(
            (parts[i], parts[i + 1]) in _SECRET_FILE_DENIED_HOME_NESTED for i in range(len(parts) - 1)
        ):
            return f"refusing to read credential-store path under the home directory: {resolved}"
    if resolved.name in _SECRET_FILE_DENIED_NAMES:
        return f"refusing to read well-known credential file: {resolved}"
    return None


def _read_secret_file(path_str: str) -> tuple[str | None, str | None]:
    """Read a secret-holding file on the MCP host; return (content, error).

    MCP-SECRETS-1: secret values must never appear as MCP call arguments —
    they would land in the agent transcript and the client log. The path
    forms below read the file locally on the MCP host and forward only the
    content to the remote service. #2793/#4155: only paths under the
    configured secrets directory are read, credential-store shapes are
    refused, and reads are size-capped.
    """
    try:
        path = Path(path_str).expanduser()
    except (OSError, RuntimeError, ValueError) as exc:
        return None, f"invalid secret file path {path_str!r}: {exc}"
    if denied := _secret_file_allowed(path):
        return None, denied
    try:
        resolved = path.resolve()
        if resolved.stat().st_size > _SECRET_FILE_MAX_BYTES:
            return None, f"secret file {path_str!r} exceeds {_SECRET_FILE_MAX_BYTES} bytes"
        return resolved.read_text().strip(), None
    except OSError as exc:
        return None, f"cannot read secret file {path_str!r}: {exc}"


# Dict keys whose values are secrets — scrubbed from serialized tool output.
_SECRET_KEY_RE = re.compile(r"secret|password|private_key|api_key|mnemonic|seed_phrase", re.IGNORECASE)


def _scrub_secrets(serialized: str, values: list[str | None]) -> str:
    """Replace secret values with ``***`` in a serialized tool result.

    ``_run_remote`` echoes the executed command into the result, so a secret
    forwarded on the remote command line would otherwise land right back in
    the transcript. The remote argv exposure itself is tracked as a
    follow-up (``aitbc http call`` has no ``--params-file``/``--body-file``).
    """
    for value in values:
        if value:
            serialized = serialized.replace(value, "***")
    return serialized


# Not read-only: the tool reads a local secret file and forwards its content
# to a remote host — exactly the confused-deputy shape clients auto-approve
# under read_only_hint (#4155).
@mcp.tool(annotations=ToolAnnotations(read_only_hint=False))
def get_ipfs_rental_token(
    access_key: Annotated[
        str,
        Field(description="The rental access key (public identifier)."),
    ],
    access_secret_file: Annotated[
        str,
        Field(
            description="Path on the MCP host to a file containing the rental access secret (the value itself is never an MCP argument)."
        ),
    ],
    role: Annotated[
        NodeRole | None,
        Field(description="Node role to query."),
    ] = None,
    host: Annotated[
        str | None,
        Field(description="Override the host for this call."),
    ] = None,
) -> str:
    """Validate an IPFS rental access token and return its CID and metadata."""
    access_secret, error = _read_secret_file(access_secret_file)
    if error:
        return _json({"error": error})
    return _scrub_secrets(
        _http_read_tool(
            role,
            host,
            "market",
            f"v1/market/ipfs/rental/{access_key}",
            {"access_secret": access_secret},
        ),
        [access_secret],
    )


@mcp.tool(annotations=ToolAnnotations(destructive_hint=True, open_world_hint=False))
def register_ipfs_rental_token(
    token_file: Annotated[
        str,
        Field(
            description=(
                "Path on the MCP host to a JSON file with the IPFS rental token data "
                "(access_key, access_secret, rental_id, offer_id, cid, buyer_address, provider_address, "
                "escrow_contract_id, status, expires_at, disk_quota_mb, size, ipfs_api, public_endpoint). "
                "The token dict itself is never an MCP argument."
            )
        ),
    ],
    dry_run: Annotated[
        bool,
        Field(description="Show the command without executing it."),
    ] = True,
    confirm: Annotated[
        bool,
        Field(description="Confirm the destructive action."),
    ] = False,
    role: Annotated[
        NodeRole | None,
        Field(description="Node role to submit to."),
    ] = None,
    host: Annotated[
        str | None,
        Field(description="Override the host for this call."),
    ] = None,
) -> str:
    """Register an IPFS rental access token with the market service."""
    token_json, error = _read_secret_file(token_file)
    if error:
        return _json({"error": error})
    try:
        token = json.loads(token_json or "")
    except json.JSONDecodeError as exc:
        return _json({"error": f"token file {token_file!r} is not valid JSON: {exc}"})
    if not isinstance(token, dict):
        return _json({"error": f"token file {token_file!r} must contain a JSON object"})
    secret_values = [str(v) for k, v in token.items() if _SECRET_KEY_RE.search(str(k))]
    return _scrub_secrets(
        _http_write_tool(
            role,
            host,
            "market",
            "v1/market/ipfs/rental-token",
            token,
            dry_run,
            confirm,
        ),
        secret_values,
    )


# ---------------------------------------------------------------------------
# Agent-staking + bounty tools (Refs #657; spec: docs/ops/mcp-agent-economics-tools.md)
#
# Each route takes a JSON body whose top-level ``signature`` authorizes the
# rest — whole-payload keccak canonical-JSON signed with
# AGENT_ECONOMICS_OPERATOR_KEY (held outside the MCP process; the tool only
# forwards a ready-made signature). dry_run/confirm gating via _http_write_tool.
# ---------------------------------------------------------------------------


@mcp.tool(annotations=ToolAnnotations(destructive_hint=True, open_world_hint=False))
def create_agent_stake(
    agent_id: Annotated[str, Field(description="Agent identifier to stake.")],
    operator_address: Annotated[str, Field(description="Operator wallet address (0x…).")],
    amount: Annotated[str, Field(description="Stake amount in compute-units.")],
    signature: Annotated[str, Field(description="Operator signature over the request body (keccak canonical-JSON).")],
    dry_run: Annotated[bool, Field(description="Show the command without executing it.")] = True,
    confirm: Annotated[bool, Field(description="Confirm the destructive action.")] = False,
    role: Annotated[NodeRole | None, Field(description="Node role to submit to.")] = None,
    host: Annotated[str | None, Field(description="Override the host for this call.")] = None,
) -> str:
    """Create a new agent stake (seals STAKE_LOCK)."""
    body = {
        "agent_id": agent_id,
        "operator_address": operator_address,
        "amount": amount,
        "signature": signature,
    }
    return _http_write_tool(role, host, "blockchain-rpc", "agent-staking/stake", body, dry_run, confirm, auth="rpc")


@mcp.tool(annotations=ToolAnnotations(destructive_hint=True, open_world_hint=False))
def add_agent_stake(
    stake_id: Annotated[str, Field(description="Existing stake identifier.")],
    amount: Annotated[str, Field(description="Top-up amount in compute-units.")],
    signature: Annotated[
        str, Field(description="Operator signature over the request body; signed stake_id must match the path.")
    ],
    dry_run: Annotated[bool, Field(description="Show the command without executing it.")] = True,
    confirm: Annotated[bool, Field(description="Confirm the destructive action.")] = False,
    role: Annotated[NodeRole | None, Field(description="Node role to submit to.")] = None,
    host: Annotated[str | None, Field(description="Override the host for this call.")] = None,
) -> str:
    """Top up an existing agent stake (seals STAKE_LOCK)."""
    body = {"stake_id": stake_id, "amount": amount, "signature": signature}
    return _http_write_tool(
        role, host, "blockchain-rpc", f"agent-staking/stake/{stake_id}/add", body, dry_run, confirm, auth="rpc"
    )


@mcp.tool(annotations=ToolAnnotations(destructive_hint=True, open_world_hint=False))
def unbond_agent_stake(
    stake_id: Annotated[str, Field(description="Stake identifier to unbond.")],
    signature: Annotated[
        str, Field(description="Operator signature over the request body; signed stake_id must match the path.")
    ],
    dry_run: Annotated[bool, Field(description="Show the command without executing it.")] = True,
    confirm: Annotated[bool, Field(description="Confirm the destructive action.")] = False,
    role: Annotated[NodeRole | None, Field(description="Node role to submit to.")] = None,
    host: Annotated[str | None, Field(description="Override the host for this call.")] = None,
) -> str:
    """Start unbonding an agent stake (record → unbonding)."""
    body = {"stake_id": stake_id, "signature": signature}
    return _http_write_tool(
        role, host, "blockchain-rpc", f"agent-staking/stake/{stake_id}/unbond", body, dry_run, confirm, auth="rpc"
    )


@mcp.tool(annotations=ToolAnnotations(destructive_hint=True, open_world_hint=False))
def complete_agent_stake(
    stake_id: Annotated[str, Field(description="Stake identifier to complete.")],
    signature: Annotated[
        str, Field(description="Operator signature over the request body; signed stake_id must match the path.")
    ],
    dry_run: Annotated[bool, Field(description="Show the command without executing it.")] = True,
    confirm: Annotated[bool, Field(description="Confirm the destructive action.")] = False,
    role: Annotated[NodeRole | None, Field(description="Node role to submit to.")] = None,
    host: Annotated[str | None, Field(description="Override the host for this call.")] = None,
) -> str:
    """Complete an unbonded agent stake (seals STAKE_RELEASE)."""
    body = {"stake_id": stake_id, "signature": signature}
    return _http_write_tool(
        role, host, "blockchain-rpc", f"agent-staking/stake/{stake_id}/complete", body, dry_run, confirm, auth="rpc"
    )


@mcp.tool(annotations=ToolAnnotations(destructive_hint=True, open_world_hint=False))
def deploy_bounty(
    bounty_id: Annotated[str, Field(description="Bounty identifier (signed — the caller chooses it before signing).")],
    user_address: Annotated[str, Field(description="Creator wallet address (0x…).")],
    reward_amount: Annotated[str, Field(description="Bounty reward in compute-units.")],
    signature: Annotated[str, Field(description="Operator signature over the request body (keccak canonical-JSON).")],
    memo: Annotated[str | None, Field(description="Bounty memo.")] = None,
    deadline_height: Annotated[int | None, Field(description="Deadline block height.")] = None,
    dry_run: Annotated[bool, Field(description="Show the command without executing it.")] = True,
    confirm: Annotated[bool, Field(description="Confirm the destructive action.")] = False,
    role: Annotated[NodeRole | None, Field(description="Node role to submit to.")] = None,
    host: Annotated[str | None, Field(description="Override the host for this call.")] = None,
) -> str:
    """Deploy a new bounty (seals BOUNTY_LOCK)."""
    body: dict[str, Any] = {
        "bounty_id": bounty_id,
        "user_address": user_address,
        "reward_amount": reward_amount,
        "signature": signature,
    }
    if memo is not None:
        body["memo"] = memo
    if deadline_height is not None:
        body["deadline_height"] = deadline_height
    return _http_write_tool(role, host, "blockchain-rpc", "bounty/deploy", body, dry_run, confirm, auth="rpc")


@mcp.tool(annotations=ToolAnnotations(destructive_hint=True, open_world_hint=False))
def submit_bounty(
    bounty_id: Annotated[str, Field(description="Bounty identifier.")],
    submission_id: Annotated[str, Field(description="Submission identifier (signed — the caller chooses it before signing).")],
    user_address: Annotated[str, Field(description="Submitter wallet address (0x…).")],
    signature: Annotated[
        str, Field(description="Operator signature over the request body; signed bounty_id must match the path.")
    ],
    memo: Annotated[str | None, Field(description="Submission memo / reference.")] = None,
    dry_run: Annotated[bool, Field(description="Show the command without executing it.")] = True,
    confirm: Annotated[bool, Field(description="Confirm the destructive action.")] = False,
    role: Annotated[NodeRole | None, Field(description="Node role to submit to.")] = None,
    host: Annotated[str | None, Field(description="Override the host for this call.")] = None,
) -> str:
    """Submit a solution for a bounty (submission record)."""
    body: dict[str, Any] = {
        "bounty_id": bounty_id,
        "submission_id": submission_id,
        "user_address": user_address,
        "signature": signature,
    }
    if memo is not None:
        body["memo"] = memo
    return _http_write_tool(role, host, "blockchain-rpc", f"bounty/{bounty_id}/submit", body, dry_run, confirm, auth="rpc")


@mcp.tool(annotations=ToolAnnotations(destructive_hint=True, open_world_hint=False))
def verify_bounty(
    bounty_id: Annotated[str, Field(description="Bounty identifier.")],
    submission_id: Annotated[str, Field(description="Submission identifier being verified.")],
    signature: Annotated[
        str, Field(description="Operator signature over the request body; signed bounty_id must match the path.")
    ],
    verified: Annotated[bool, Field(description="Verdict — true seals BOUNTY_PAYOUT, false rejects the submission.")] = True,
    dry_run: Annotated[bool, Field(description="Show the command without executing it.")] = True,
    confirm: Annotated[bool, Field(description="Confirm the destructive action.")] = False,
    role: Annotated[NodeRole | None, Field(description="Node role to submit to.")] = None,
    host: Annotated[str | None, Field(description="Override the host for this call.")] = None,
) -> str:
    """Verify a bounty submission (seals BOUNTY_PAYOUT when verified; 409 until the lock is funded)."""
    body = {"bounty_id": bounty_id, "submission_id": submission_id, "verified": verified, "signature": signature}
    return _http_write_tool(role, host, "blockchain-rpc", f"bounty/{bounty_id}/verify", body, dry_run, confirm, auth="rpc")


@mcp.tool(annotations=ToolAnnotations(destructive_hint=True, open_world_hint=False))
def dispute_bounty(
    bounty_id: Annotated[str, Field(description="Bounty identifier.")],
    signature: Annotated[
        str, Field(description="Operator signature over the request body; signed bounty_id must match the path.")
    ],
    submission_id: Annotated[str | None, Field(description="Submission to mark disputed.")] = None,
    reason: Annotated[str | None, Field(description="Dispute reason.")] = None,
    dry_run: Annotated[bool, Field(description="Show the command without executing it.")] = True,
    confirm: Annotated[bool, Field(description="Confirm the destructive action.")] = False,
    role: Annotated[NodeRole | None, Field(description="Node role to submit to.")] = None,
    host: Annotated[str | None, Field(description="Override the host for this call.")] = None,
) -> str:
    """Dispute a bounty submission (status memo)."""
    body: dict[str, Any] = {"bounty_id": bounty_id, "signature": signature}
    if submission_id is not None:
        body["submission_id"] = submission_id
    if reason is not None:
        body["reason"] = reason
    return _http_write_tool(role, host, "blockchain-rpc", f"bounty/{bounty_id}/dispute", body, dry_run, confirm, auth="rpc")


@mcp.tool(annotations=ToolAnnotations(destructive_hint=True, open_world_hint=False))
def expire_bounty(
    bounty_id: Annotated[str, Field(description="Bounty identifier.")],
    user_address: Annotated[str, Field(description="Creator wallet address the refund returns to (0x…).")],
    signature: Annotated[
        str, Field(description="Operator signature over the request body; signed bounty_id must match the path.")
    ],
    dry_run: Annotated[bool, Field(description="Show the command without executing it.")] = True,
    confirm: Annotated[bool, Field(description="Confirm the destructive action.")] = False,
    role: Annotated[NodeRole | None, Field(description="Node role to submit to.")] = None,
    host: Annotated[str | None, Field(description="Override the host for this call.")] = None,
) -> str:
    """Expire a bounty past its deadline (seals BOUNTY_REFUND)."""
    body = {"bounty_id": bounty_id, "user_address": user_address, "signature": signature}
    return _http_write_tool(role, host, "blockchain-rpc", f"bounty/{bounty_id}/expire", body, dry_run, confirm, auth="rpc")


# ---------------------------------------------------------------------------
# Bridge / cross-chain / ETH-AITBC bridge domain tools (split out, #1860)
# ---------------------------------------------------------------------------

import aitbc_mcp_rpc_tools_bridge as _aitbc_mcp_rpc_tools_bridge  # noqa: F401

# Re-export the moved tools as aitbc_mcp_rpc_tools.<name> so existing
# callers and tests keep working unchanged.
from aitbc_mcp_rpc_tools_bridge import (  # noqa: F401
    eth_bridge_withdraw_build,
    eth_bridge_withdraw_estimate,
    eth_bridge_withdraw_submit,
    get_bridge_balance,
    get_bridge_block_header,
    get_bridge_oracle_status,
    get_bridge_security_status,
    get_bridge_transfer_proof,
    get_bridge_validators,
    get_cross_chain_bridge,
    get_cross_chain_stats,
    get_cross_chain_swap,
    get_eth_bridge_deposit_instructions,
    get_eth_bridge_status,
    get_eth_bridge_status_redacted,
    get_eth_bridge_withdrawal,
    list_cross_chain_swaps,
    list_eth_bridge_withdrawals,
)


def _rpc_helper_forwarder(name: str):
    """Return a callable that resolves ``name`` in this module at call time."""

    def _forwarder(*args: Any, **kwargs: Any) -> Any:
        return globals()[name](*args, **kwargs)

    return _forwarder


# The moved tools resolve helper names in their own module globals. Rebind
# those names to forwarders into this module so monkeypatching
# aitbc_mcp_rpc_tools._run_http / _http_read_tool / etc. in tests keeps
# working exactly as it did before the split. (_http_write_tool already
# lives here, so it is patch-transparent on its own.)
for _helper_name in ("_host_for_role", "_http_read_tool", "_json", "_run_http"):
    setattr(_aitbc_mcp_rpc_tools_bridge, _helper_name, _rpc_helper_forwarder(_helper_name))
del _helper_name
