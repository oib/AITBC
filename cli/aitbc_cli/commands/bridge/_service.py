"""Service and validator commands for ``aitbc bridge`` (start/stop/health/security/register/oracle)."""

import asyncio
import json
import secrets
from datetime import UTC, datetime
from typing import Any

import click
import httpx

from ._group import _get_bridge_client, bridge
from ._helpers import (
    BRIDGE_ADMIN_KEY_ENV,
    BRIDGE_PRIVATE_KEY_ENV,
    _OPS_ERRORS,
    _SERVICE_NAME,
    _abort_ops,
    _derive_address,
    _event_bridge_status,
    _resolve_bridge_key,
    _sign_dict,
    _systemctl,
)
from ...utils import output
from ...utils.error_handling import abort


@bridge.command(
    epilog="""Examples:

  aitbc bridge start"""
)
@click.pass_context
def start(ctx):
    """Start the blockchain event bridge service."""
    ok, msg = _systemctl("start")
    if not ok:
        abort(ctx, f"Failed to start bridge service: {msg}")
        return
    import time

    time.sleep(2)
    result = _event_bridge_status()
    result["action"] = "start"
    result["service"] = _SERVICE_NAME
    # #2557: 'Bridge Started' + exit 0 while the service never came up is a
    # lie — fail with the HTTP/systemd reason when it isn't active.
    if result.get("bridge_status") != "active":
        abort(ctx, f"Bridge service did not come up: {result.get('status', 'unknown')}")
        return
    output(result, ctx.obj.get("output_format", "table"), title="Bridge Started")


@bridge.command(
    epilog="""Examples:

  aitbc bridge stop"""
)
@click.pass_context
def stop(ctx):
    """Stop the blockchain event bridge service."""
    ok, msg = _systemctl("stop")
    if not ok:
        abort(ctx, f"Failed to stop bridge service: {msg}")
        return
    output(
        {"status": "stopped", "bridge_status": "stopped", "action": "stop", "service": _SERVICE_NAME},
        ctx.obj.get("output_format", "table"),
        title="Bridge Stopped",
    )


@bridge.command(
    epilog="""Examples:

  aitbc bridge health

  aitbc bridge health --rpc-url http://node2.example.net:8202/rpc"""
)
@click.option("--rpc-url", default="http://localhost:8202/rpc", help="Blockchain RPC URL")
@click.pass_context
def health(ctx, rpc_url):
    """Check the bridge service health and connected node status."""

    async def _health():
        client = _get_bridge_client(rpc_url)
        async with client:
            return await client.health()

    try:
        result = asyncio.run(_health())
        output(result, ctx.obj.get("output_format", "table"), title="Bridge Health")
    except _OPS_ERRORS as e:
        _abort_ops(ctx, "Bridge health check failed", e)


@bridge.command(
    name="security-status",
    epilog="""Examples:

  aitbc bridge security-status

  aitbc --output json bridge security-status""",
)
@click.option("--rpc-url", default="http://localhost:8202/rpc", help="Blockchain RPC URL")
@click.pass_context
def security_status(ctx, rpc_url):
    """Get bridge security status, multi-sig configuration, and threshold."""

    async def _security_status():
        client = _get_bridge_client(rpc_url)
        async with client:
            return await client.security_status()

    try:
        result = asyncio.run(_security_status())
        output(result, ctx.obj.get("output_format", "table"), title="Bridge Security Status")
    except _OPS_ERRORS as e:
        _abort_ops(ctx, "Failed to get bridge security status", e)


@bridge.command(
    name="validators",
    epilog="""Examples:

  aitbc bridge validators --chain-id ait-mainnet

  aitbc bridge validators --chain-id ait-mainnet --epoch 3

  aitbc --output json bridge validators --chain-id ait-mainnet""",
)
@click.option("--chain-id", required=True, help="Chain ID whose registered validator set to list")
@click.option("--epoch", default=None, type=int, help="Validator-set epoch (default: current)")
@click.option("--rpc-url", default="http://localhost:8202/rpc", help="Blockchain RPC URL")
@click.pass_context
def validators(ctx, chain_id, epoch, rpc_url):
    """List the bridge validator set registered for a chain."""

    async def _validators():
        client = _get_bridge_client(rpc_url)
        async with client:
            return await client.get_validator_set(chain_id, epoch)

    try:
        result = asyncio.run(_validators())
        output(result, ctx.obj.get("output_format", "table"), title=f"Bridge Validators — {chain_id}")
    except _OPS_ERRORS as e:
        _abort_ops(ctx, "Failed to get bridge validator set", e)


@bridge.command(
    name="register-validator",
    epilog="""Examples:

  aitbc bridge register-validator --chain-id ait-mainnet --address 0xAbc... --public-key 0xPub... --private-key 0xPriv...

  aitbc bridge register-validator --chain-id ait-mainnet --address 0xAbc... --public-key 0xPub... --private-key 0xPriv... --admin-private-key 0xAdmin...""",
)
@click.option("--chain-id", required=True, help="Chain ID the validator serves")
@click.option("--address", required=True, help="Validator's checksum address (0x...)")
@click.option("--public-key", required=True, help="Validator's secp256k1 public key hex (0x...)")
@click.option(
    "--private-key",
    default=None,
    help="DEPRECATED: validator's private key hex for signing the registration request "
    "(exposes the key in the process list; prefer --private-key-file, $AITBC_BRIDGE_PRIVATE_KEY, or the prompt)",
)
@click.option(
    "--private-key-file",
    "private_key_file",
    type=click.Path(exists=True),
    help="File containing the validator's private key hex",
)
@click.option(
    "--admin-private-key",
    default=None,
    help="DEPRECATED: bridge admin private key hex, required when bridge_release_enabled=true "
    "(exposes the key in the process list; prefer --admin-private-key-file, $AITBC_BRIDGE_ADMIN_PRIVATE_KEY, or the prompt)",
)
@click.option(
    "--admin-private-key-file",
    "admin_private_key_file",
    type=click.Path(exists=True),
    help="File containing the bridge admin private key hex",
)
@click.option("--admin-address", default=None, help="Bridge admin address (defaults to address of admin-private-key)")
@click.option("--epoch", default=0, type=int, help="Validator set epoch number (default: 0)")
@click.option("--rpc-url", default="http://localhost:8202/rpc", help="Blockchain RPC URL")
@click.pass_context
def register_validator(
    ctx,
    chain_id,
    address,
    public_key,
    private_key,
    private_key_file,
    admin_private_key,
    admin_private_key_file,
    admin_address,
    epoch,
    rpc_url,
):
    """Register a bridge validator for multi-sig operations on a chain."""

    private_key = _resolve_bridge_key(
        argv_value=private_key,
        key_file=private_key_file,
        env_name=BRIDGE_PRIVATE_KEY_ENV,
        required=True,
        option="private-key",
    )
    if private_key is None:
        abort(ctx, "a validator private key is required")
    admin_private_key = _resolve_bridge_key(
        argv_value=admin_private_key,
        key_file=admin_private_key_file,
        env_name=BRIDGE_ADMIN_KEY_ENV,
        required=False,
        option="admin-private-key",
    )

    # Sign the registration request
    from aitbc.crypto.crypto import sign_transaction_hash

    # Build the canonical message for signing (matches RPC endpoint's verify_request_signature)
    sign_data = {"chain_id": chain_id, "address": address, "public_key": public_key, "action": "register"}
    msg = json.dumps(sign_data, sort_keys=True, separators=(",", ":")).encode()
    from eth_utils import keccak

    signature = sign_transaction_hash("0x" + keccak(msg).hex(), private_key)

    admin_address = admin_address or (_derive_address(admin_private_key) if admin_private_key else None)

    payload: dict[str, Any] = {
        "chain_id": chain_id,
        "address": address,
        "public_key": public_key,
        "signature": signature,
        "epoch": epoch,
    }
    if admin_private_key and admin_address:
        payload["admin_address"] = admin_address
        # Freshness/target fields the node's replay guard requires in signed payloads.
        # target_chain_id binds the node SERVING the request — its own chain
        # id, not the chain being registered (Refs #679).
        payload["issued_at"] = datetime.now(UTC).isoformat()
        payload["nonce"] = secrets.token_hex(16)
        payload["target_chain_id"] = chain_id  # fallback: same-chain registrations still work unprobed
        try:
            info = httpx.get(f"{rpc_url.rstrip('/')}/network-info", timeout=5).json()
            if info.get("node_id") not in (None, "unknown"):
                payload["target_node_id"] = info["node_id"]
            if info.get("chain_id"):
                payload["target_chain_id"] = info["chain_id"]
        # optional metadata probe: the unsigned payload still works
        except _OPS_ERRORS:  # noqa: BLE001,S110
            pass
        # Admin signature covers the payload excluding admin_signature itself
        sign_payload = {k: v for k, v in payload.items() if k != "admin_signature"}
        payload["admin_signature"] = _sign_dict(admin_private_key, sign_payload)

    async def _register():
        client = _get_bridge_client(rpc_url)
        async with client:
            return await client.register_validator(
                chain_id=chain_id,
                address=address,
                public_key=public_key,
                signature=signature,
                epoch=epoch,
                admin_address=payload.get("admin_address"),
                admin_signature=payload.get("admin_signature"),
                issued_at=payload.get("issued_at"),
                nonce=payload.get("nonce"),
                target_chain_id=payload.get("target_chain_id"),
                target_node_id=payload.get("target_node_id"),
            )

    try:
        result = asyncio.run(_register())
        output(result, ctx.obj.get("output_format", "table"), title="Validator Registration")
    except _OPS_ERRORS as e:
        _abort_ops(ctx, "Validator registration failed", e)


@bridge.command(
    name="oracle-status",
    epilog="""Examples:

  aitbc bridge oracle-status

  aitbc bridge oracle-status --rpc-url http://node2.example.net:8202/rpc""",
)
@click.option("--rpc-url", default="http://localhost:8202/rpc", help="Blockchain RPC URL")
@click.pass_context
def oracle_status(ctx, rpc_url):
    """Get bridge oracle and verification status."""

    async def _oracle_status():
        client = _get_bridge_client(rpc_url)
        async with client:
            return await client.oracle_status()

    try:
        result = asyncio.run(_oracle_status())
        output(result, ctx.obj.get("output_format", "table"), title="Bridge Oracle Status")
    except _OPS_ERRORS as e:
        _abort_ops(ctx, "Failed to get bridge oracle status", e)
