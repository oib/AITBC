"""Mining commands for AITBC CLI"""

import json
from pathlib import Path
from typing import Any, cast

import click

from aitbc.blockchain.mining_auth import (
    ACTION_MINING_MINERS,
    ACTION_MINING_START,
    ACTION_MINING_STATUS,
    ACTION_MINING_STOP,
    ISSUED_AT_HEADER,
    NONCE_HEADER,
    SIGNATURE_HEADER,
    new_mining_proof_fields,
    sign_mining_request,
)
from aitbc.exceptions import AITBCError

from ..utils import success
from ..utils.error_handling import CLIError, abort, is_unauthorized
from ..utils.http_client import KEYSTORE_DIR, AITBCHTTPClient, NetworkError, http_response_status
from ..utils.wallet_loader import load_wallet_for_payment
from ..utils.wallet_paths import wallet_search_dirs
from ..utils.wallet_secret import wallet_password_options

DEFAULT_RPC_URL = "http://localhost:8202"

# Expected failure surface for the RPC command fallbacks below (#1860):
# aitbc/CLI error hierarchies plus filesystem, parse and data-shape builtins.
_MINING_ERRORS = (
    AITBCError,
    CLIError,
    OSError,
    ArithmeticError,
    ValueError,
    KeyError,
    TypeError,
    AttributeError,
    RuntimeError,
)


def _keystore_dirs() -> list[Path]:
    # Shared wallet search order (configured dir, then service wallet dir),
    # plus the legacy daemon keystore which only this command still reads.
    return [*wallet_search_dirs(), Path(KEYSTORE_DIR)]


def _find_wallet_path(wallet_name: str) -> Path | None:
    """Find a wallet file by name in the known keystore directories."""
    for directory in _keystore_dirs():
        candidate = directory / f"{wallet_name}.json"
        if candidate.exists():
            return candidate
    return None


def _default_wallet_name() -> str:
    """Return the first wallet name found in the default keystore directories."""
    for directory in _keystore_dirs():
        if directory.exists():
            for entry in sorted(directory.glob("*.json")):
                # Skip non-wallet JSON files such as genesis.json
                if entry.name.startswith("."):
                    continue
                try:
                    with open(entry) as f:
                        data = json.load(f)
                    if "address" in data:
                        return entry.stem
                except (json.JSONDecodeError, OSError):
                    continue
    raise FileNotFoundError("No wallet found in keystore")


def _load_signing_wallet(
    ctx: click.Context,
    wallet_name: str,
    password: str | None,
    password_file: str | None,
    password_stdin: bool,
) -> tuple[str, str]:
    """``(address, private_key)`` that signs mining requests (#4761).

    The mining RPC routes verify a wallet signature over the request on
    hardened nodes (``TRUST_X_WALLET_ADDRESS`` unset, #3052), so every
    command needs the key — not just the address. Resolution prefers the
    file ``_find_wallet_path`` locates (it also covers the legacy daemon
    keystore dir) and falls back to the shared name search; encrypted
    wallets go through the standard ``--password*`` options.
    """
    wallet_path = _find_wallet_path(wallet_name)
    if wallet_path is not None:
        address, private_key, _ = load_wallet_for_payment(
            ctx,
            wallet_path=str(wallet_path),
            password=password,
            password_file=password_file,
            password_stdin=password_stdin,
            require_private_key=True,
        )
    else:
        address, private_key, _ = load_wallet_for_payment(
            ctx,
            wallet_name=wallet_name,
            password=password,
            password_file=password_file,
            password_stdin=password_stdin,
            require_private_key=True,
        )
    if not private_key:
        abort(ctx, f"Wallet '{wallet_name}' has no usable private key for signing mining requests")
    return address, cast(str, private_key)


def _client(rpc_url: str, wallet_address: str | None = None) -> AITBCHTTPClient:
    """Build an HTTP client for the blockchain RPC, optionally with auth header."""
    headers: dict[str, str] = {}
    if wallet_address:
        headers["X-Wallet-Address"] = wallet_address
    return AITBCHTTPClient(base_url=rpc_url, headers=headers, timeout=30)


def _chain_id(client: AITBCHTTPClient) -> str:
    """Chain id of the serving node — the domain the signature binds (#3073)."""
    info = client.get("/rpc/info")
    chain_id = info.get("chain_id") if isinstance(info, dict) else None
    if not isinstance(chain_id, str) or not chain_id:
        raise ValueError("Node did not report a chain_id via GET /rpc/info — cannot bind the mining signature domain")
    return chain_id


def _signed_headers(address: str, private_key: str, action: str, payload: dict[str, Any], chain_id: str) -> dict[str, str]:
    """Proof headers for the GET mining routes (they have no body to sign into)."""
    proof = new_mining_proof_fields()
    return {
        "X-Wallet-Address": address,
        SIGNATURE_HEADER: sign_mining_request(
            private_key,
            action=action,
            address=address,
            payload=payload,
            issued_at=int(proof["issued_at"]),
            nonce=str(proof["nonce"]),
            chain_id=chain_id,
        ),
        ISSUED_AT_HEADER: str(proof["issued_at"]),
        NONCE_HEADER: str(proof["nonce"]),
    }


def _signed_body(address: str, private_key: str, action: str, payload: dict[str, Any], chain_id: str) -> dict[str, Any]:
    """Business payload plus the signature proof fields — dispute-write style."""
    proof = new_mining_proof_fields()
    return {
        **payload,
        "signature": sign_mining_request(
            private_key,
            action=action,
            address=address,
            payload=payload,
            issued_at=int(proof["issued_at"]),
            nonce=str(proof["nonce"]),
            chain_id=chain_id,
        ),
        "issued_at": proof["issued_at"],
        "nonce": proof["nonce"],
    }


def _signing_error_hint() -> str:
    return (
        "Authentication failed. Mining requests are signed with the wallet's "
        "private key — pass --wallet <name> (or --wallet-name) naming a keystore "
        "that holds it. The node verifies a wallet signature over the request; "
        "a bare X-Wallet-Address header is only accepted when the node runs "
        "TRUST_X_WALLET_ADDRESS=true (#4761)."
    )


@click.group(
    epilog="""Examples:

  aitbc mining start --wallet-name wallet-1

  aitbc mining status --wallet wallet-1"""
)
def mining():
    """Start, stop, and monitor mining operations using a wallet."""
    pass


@mining.command(
    epilog="""Examples:

  aitbc mining start --wallet-name wallet-1

  aitbc mining start --wallet-name wallet-1 --threads 4"""
)
@click.option("--wallet-name", "wallet_name", required=True, help="The Wallet name.")
@click.option("--threads", type=int, default=1, help="Number of mining threads")
@click.option("--rpc-url", help="Blockchain RPC URL")
@wallet_password_options
@click.pass_context
def start(ctx: click.Context, wallet_name: str, threads: int, rpc_url: str | None, password, password_file, password_stdin):
    """Start mining with a specified wallet and optional thread count."""
    if not rpc_url:
        rpc_url = DEFAULT_RPC_URL

    try:
        address, private_key = _load_signing_wallet(ctx, wallet_name, password, password_file, password_stdin)
    except FileNotFoundError as e:
        abort(ctx, str(e), from_exception=e)

    mining_config: dict[str, Any] = {"miner_address": address, "threads": threads, "enabled": True}

    try:
        http_client = _client(rpc_url, address)
        chain_id = _chain_id(http_client)
        body = _signed_body(address, private_key, ACTION_MINING_START, mining_config, chain_id)
        result = http_client.post("/rpc/mining/start", json=body)
        success(f"Mining started with wallet '{wallet_name}'")
        click.echo(f"Miner address: {address}")
        click.echo(f"Threads: {threads}")
        click.echo(f"Status: {result.get('status', 'started')}")
    except NetworkError as e:
        if is_unauthorized(e):
            abort(ctx, _signing_error_hint(), from_exception=e)
        elif http_response_status(e) == 404:
            abort(ctx, "Mining RPC endpoint not found. Check blockchain-node RPC configuration.", from_exception=e)
        else:
            abort(ctx, f"Error starting mining: {e}", from_exception=e)
    except _MINING_ERRORS as e:
        abort(ctx, f"Error: {e}", from_exception=e)


@mining.command(
    epilog="""Examples:

  aitbc mining stop

  aitbc mining stop --wallet wallet-1"""
)
@click.option("--wallet", "wallet_name", help="Miner wallet to stop (default: first wallet found)")
@click.option("--rpc-url", help="Blockchain RPC URL")
@wallet_password_options
@click.pass_context
def stop(ctx: click.Context, wallet_name: str | None, rpc_url: str | None, password, password_file, password_stdin):
    """Stop mining for the selected wallet's miner row only.

    The RPC scopes the stop to rows owned by the authenticated wallet —
    other operators' miner rows are untouched (#2407).
    """
    if not rpc_url:
        rpc_url = DEFAULT_RPC_URL

    try:
        wallet = wallet_name or _default_wallet_name()
        address, private_key = _load_signing_wallet(ctx, wallet, password, password_file, password_stdin)
    except FileNotFoundError as e:
        abort(ctx, str(e), from_exception=e)

    try:
        http_client = _client(rpc_url, address)
        chain_id = _chain_id(http_client)
        payload = {"miner_address": address}
        result = http_client.post(
            "/rpc/mining/stop", json=_signed_body(address, private_key, ACTION_MINING_STOP, payload, chain_id)
        )
        stopped = result.get("miner_addresses") or []
        already = result.get("already_stopped", 0)
        if stopped:
            success(f"Mining stopped for {', '.join(stopped)}")
        elif already:
            success("Mining already stopped")
        else:
            success("Mining stopped")
        click.echo(f"Status: {result.get('status', 'stopped')}")
    except NetworkError as e:
        if is_unauthorized(e):
            abort(ctx, _signing_error_hint(), from_exception=e)
        else:
            abort(ctx, f"Error stopping mining: {e}", from_exception=e)
    except _MINING_ERRORS as e:
        abort(ctx, f"Error: {e}", from_exception=e)


@mining.command(
    epilog="""Examples:

  aitbc mining status

  aitbc mining status --wallet wallet-1"""
)
@click.option("--wallet", "wallet_name", help="Wallet to use for request signing")
@click.option("--rpc-url", help="Blockchain RPC URL")
@wallet_password_options
@click.pass_context
def status(ctx: click.Context, wallet_name: str | None, rpc_url: str | None, password, password_file, password_stdin):
    """Get the current mining status for a wallet."""
    if not rpc_url:
        rpc_url = DEFAULT_RPC_URL

    try:
        wallet = wallet_name or _default_wallet_name()
        address, private_key = _load_signing_wallet(ctx, wallet, password, password_file, password_stdin)
    except FileNotFoundError as e:
        abort(ctx, str(e), from_exception=e)

    try:
        http_client = _client(rpc_url, address)
        chain_id = _chain_id(http_client)
        headers = _signed_headers(address, private_key, ACTION_MINING_STATUS, {}, chain_id)
        result = http_client.get("/rpc/mining/status", headers=headers)
        success("Mining status:")
        click.echo(json.dumps(result, indent=2))
    except NetworkError as e:
        if is_unauthorized(e):
            abort(ctx, _signing_error_hint(), from_exception=e)
        else:
            abort(ctx, f"Error getting mining status: {e}", from_exception=e)
    except _MINING_ERRORS as e:
        abort(ctx, f"Error: {e}", from_exception=e)


@mining.command(
    name="list",
    epilog="""Examples:

  aitbc mining list

  aitbc mining list --wallet wallet-1""",
)
@click.option("--wallet", "wallet_name", help="Wallet to use for request signing")
@click.option("--all", "show_all", is_flag=True, help="Show all registry rows, including disabled miners")
@click.option("--rpc-url", help="Blockchain RPC URL")
@wallet_password_options
@click.pass_context
def list_miners(
    ctx: click.Context, wallet_name: str | None, show_all: bool, rpc_url: str | None, password, password_file, password_stdin
):
    """List enabled miners (add --all for the full registry including disabled rows)."""
    if not rpc_url:
        rpc_url = DEFAULT_RPC_URL

    try:
        wallet = wallet_name or _default_wallet_name()
        address, private_key = _load_signing_wallet(ctx, wallet, password, password_file, password_stdin)
    except FileNotFoundError as e:
        abort(ctx, str(e), from_exception=e)

    try:
        http_client = _client(rpc_url, address)
        chain_id = _chain_id(http_client)
        headers = _signed_headers(address, private_key, ACTION_MINING_MINERS, {}, chain_id)
        result = http_client.get("/rpc/mining/miners", headers=headers)
        if not show_all and isinstance(result, dict):
            miners = [m for m in result.get("miners", []) if m.get("enabled")]
            result = {**result, "miners": miners, "count": len(miners)}
        success("Active miners:" if not show_all else "All miners:")
        click.echo(json.dumps(result, indent=2))
    except NetworkError as e:
        if is_unauthorized(e):
            abort(ctx, _signing_error_hint(), from_exception=e)
        else:
            abort(ctx, f"Error listing miners: {e}", from_exception=e)
    except _MINING_ERRORS as e:
        abort(ctx, f"Error: {e}", from_exception=e)
