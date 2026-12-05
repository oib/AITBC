"""Typed MCP tools for the AITBC on-chain liquidity pools."""

from __future__ import annotations

from typing import Annotated, Any

from mcp.types import ToolAnnotations
from pydantic import Field

from aitbc_mcp_server import (
    NodeRole,
    _host_for_role,
    _json,
    _run_http,
    mcp,
)

from aitbc.utils.units import ait_to_units


def _call_liquidity(
    role: str | None,
    host: str | None,
    path: str,
    method: str = "GET",
    body: dict[str, Any] | None = None,
    timeout: int = 30,
) -> dict[str, Any]:
    """Call a blockchain-rpc liquidity endpoint."""
    target = _host_for_role(role, host)
    return _run_http(
        target,
        "blockchain-rpc",
        path,
        method,
        None,
        body,
        timeout,
        auth="none",
    )


@mcp.tool(annotations=ToolAnnotations(read_only_hint=True))
def list_liquidity_pools(
    role: Annotated[
        NodeRole | None,
        Field(description="Node role to query."),
    ] = None,
    host: Annotated[
        str | None,
        Field(description="Override the host for this call."),
    ] = None,
) -> str:
    """List all on-chain liquidity pools."""
    return _json(_call_liquidity(role, host, "liquidity/pools"))


@mcp.tool(annotations=ToolAnnotations(read_only_hint=True))
def get_liquidity_pool(
    pool_id: Annotated[
        str,
        Field(description="Pool identifier, e.g. 'main'."),
    ] = "main",
    role: Annotated[
        NodeRole | None,
        Field(description="Node role to query."),
    ] = None,
    host: Annotated[
        str | None,
        Field(description="Override the host for this call."),
    ] = None,
) -> str:
    """Get the state of a single on-chain liquidity pool."""
    return _json(_call_liquidity(role, host, f"liquidity/pools/{pool_id}"))


@mcp.tool(annotations=ToolAnnotations(read_only_hint=True))
def get_liquidity_stakes(
    address: Annotated[
        str,
        Field(description="Wallet address to query stakes for."),
    ],
    pool_id: Annotated[
        str | None,
        Field(description="Filter stakes by pool identifier."),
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
    """List on-chain liquidity stakes for an address."""
    # The stakes route has no pool filter and the path validator refuses a
    # "?pool_id=" query suffix — filter the returned list in-tool instead;
    # each stake already carries its pool_id (#4164).
    result = _call_liquidity(role, host, f"liquidity/stakes/{address}")
    if pool_id and isinstance(result, dict) and isinstance(result.get("stakes"), list):
        result["stakes"] = [s for s in result["stakes"] if s.get("pool_id") == pool_id]
    return _json(result)


@mcp.tool(annotations=ToolAnnotations(read_only_hint=False))  # #2791: POST endpoint — not auto-approvable read-only
def build_liquidity_deposit(
    address: Annotated[
        str,
        Field(description="Sender wallet address."),
    ],
    amount_ait: Annotated[
        str,
        Field(description="Amount to stake in AIT (e.g. '10')."),
    ],
    pool_id: Annotated[
        str,
        Field(description="Pool identifier to deposit into."),
    ] = "main",
    lock_days: Annotated[
        int,
        Field(description="Lock period in days (higher APY).", ge=0),
    ] = 0,
    fee_ait: Annotated[
        str,
        Field(description="Transaction fee in AIT (e.g. '0.01')."),
    ] = "0.01",
    role: Annotated[
        NodeRole | None,
        Field(description="Node role to query."),
    ] = None,
    host: Annotated[
        str | None,
        Field(description="Override the host for this call."),
    ] = None,
) -> str:
    """Build an unsigned on-chain liquidity deposit transaction."""
    body = {
        "address": address,
        "amount": ait_to_units(amount_ait),
        "pool_id": pool_id,
        "lock_days": lock_days,
        "fee": ait_to_units(fee_ait),
    }
    return _json(_call_liquidity(role, host, "liquidity/build-deposit", method="POST", body=body))


@mcp.tool(annotations=ToolAnnotations(read_only_hint=False))  # #2791: POST endpoint — not auto-approvable read-only
def build_liquidity_withdraw(
    address: Annotated[
        str,
        Field(description="Sender wallet address."),
    ],
    stake_id: Annotated[
        str,
        Field(description="Stake identifier to withdraw."),
    ],
    pool_id: Annotated[
        str,
        Field(description="Pool the stake belongs to."),
    ] = "main",
    fee_ait: Annotated[
        str,
        Field(description="Transaction fee in AIT (e.g. '0.01')."),
    ] = "0.01",
    role: Annotated[
        NodeRole | None,
        Field(description="Node role to query."),
    ] = None,
    host: Annotated[
        str | None,
        Field(description="Override the host for this call."),
    ] = None,
) -> str:
    """Build an unsigned on-chain liquidity withdraw transaction."""
    body = {
        "address": address,
        "stake_id": stake_id,
        "pool_id": pool_id,
        "fee": ait_to_units(fee_ait),
    }
    return _json(_call_liquidity(role, host, "liquidity/build-withdraw", method="POST", body=body))


@mcp.tool(annotations=ToolAnnotations(read_only_hint=False))  # #2791: POST endpoint — not auto-approvable read-only
def build_liquidity_claim(
    address: Annotated[
        str,
        Field(description="Sender wallet address."),
    ],
    stake_id: Annotated[
        str,
        Field(description="Stake identifier to claim rewards for."),
    ],
    pool_id: Annotated[
        str,
        Field(description="Pool the stake belongs to."),
    ] = "main",
    fee_ait: Annotated[
        str,
        Field(description="Transaction fee in AIT (e.g. '0.01')."),
    ] = "0.01",
    role: Annotated[
        NodeRole | None,
        Field(description="Node role to query."),
    ] = None,
    host: Annotated[
        str | None,
        Field(description="Override the host for this call."),
    ] = None,
) -> str:
    """Build an unsigned on-chain liquidity claim rewards transaction."""
    body = {
        "address": address,
        "stake_id": stake_id,
        "pool_id": pool_id,
        "fee": ait_to_units(fee_ait),
    }
    return _json(_call_liquidity(role, host, "liquidity/build-claim", method="POST", body=body))
