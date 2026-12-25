"""Typed MCP tools for AITBC governance — extracted from aitbc_mcp_rpc_tools.

#5251: the monolith sat exactly at its grandfathered module-size ceiling, so
the required ``proposal_type`` field on the creation tool could not land
without the ratchet failing the push. The governance family (five tools plus
their private signing helper) is coherent and self-contained — it moves here
verbatim. ``_attach_request_signature`` moves with it: only the vote/execute
tools use it, and its adjacency to the creation tool in the monolith is how
the decorator once landed on the helper instead of the tool (#2773) — the
extraction makes that accident structurally impossible.
"""

from __future__ import annotations

from typing import Annotated, Any

from mcp.types import ToolAnnotations
from pydantic import Field

from aitbc_mcp_rpc_tools import _http_write_tool
from aitbc_mcp_server import (
    NodeRole,
    _http_read_tool,
    mcp,
)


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
    proposal_type: Annotated[
        str,
        Field(
            description="Proposal type (parameter_change, fund_allocation, general, emergency, ...). "
            "Required — untyped proposals are refused: the chain reads a typeless payload as a "
            "parameter change regardless of what voters see (#5251)."
        ),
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
        "proposal_type": proposal_type,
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
