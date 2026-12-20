"""
Edge API CLI Commands
Commands for interacting with the Edge API service
"""

from decimal import Decimal
from typing import Any

import click
import httpx

from aitbc.crypto.signature_recovery import canonical_address
from aitbc.exceptions import AITBCError

from ..auth import jwt_claims
from ..config import get_config
from ..utils import DECIMAL, info, output, resolve_output_format, success, warning
from ..utils.agent_signing import (
    agent_login_token,
    check_registry_binding,
    find_agents_by_identity,
    load_signing_wallet,
)
from ..utils.error_handling import CLIError, abort
from ..utils.http_client import AITBCHTTPClient, NetworkError, auth_client_kwargs, get_logger
from ..utils.wallet_secret import wallet_password_options
from .agent_sdk import _load_agent_config, resolve_coordinator_url

# Initialize logger
logger = get_logger(__name__)

# Expected failure surface for the edge command handlers: filesystem/JSON,
# data-shape, SDK/runtime errors, httpx transport/HTTP errors, and both error
# hierarchies. RuntimeError covers generic runtime failures; abort() raises
# CLIError (already listed), preserving the previous re-abort behaviour.
# BaseExceptions still propagate (#1864).
_OPS_ERRORS = (
    OSError,
    ValueError,
    KeyError,
    TypeError,
    AttributeError,
    RuntimeError,
    CLIError,
    AITBCError,
    httpx.HTTPError,
)

# The edge service answers ``{"success": false, "message": ...}`` for real
# failures and for some by-design idempotent outcomes alike, with no
# machine-readable code to tell them apart. The CLI can only match the
# message text, so the markers below are kept tight and specific to the
# service's exact wording — a loose substring would turn a genuine refusal
# into exit 0. Known cases (apps/edge):
#   - island bridge: the only failure path in IslandManager.request_bridge
#     is "already a member of the target island" — the desired end state
#     (connectivity) already holds, so this is benign.
#   - database init-db: the only success:false is "Database <id> already
#     exists" — an idempotent re-init.
# island join needs no entry (already-member is success:true upstream) and
# island leave needs none either: the service carries a machine-readable
# ``code`` — ``not_member`` is idempotent (exit 0) while
# ``forbidden_default`` and legacy codeless refusals abort.
_BENIGN_REFUSAL_MARKERS: dict[str, tuple[str, ...]] = {
    "bridge": ("already be a member", "already a member", "already bridged"),
    "init_db": ("already exists",),
}


def _is_benign_refusal(kind: str, result: dict[str, Any]) -> bool:
    """True when a ``success:false`` response is a known idempotent outcome."""
    message = str(result.get("message") or "").lower()
    return any(marker in message for marker in _BENIGN_REFUSAL_MARKERS.get(kind, ()))


@click.group(
    epilog="""Examples:

  aitbc edge status

  aitbc edge island list"""
)
def edge():
    """Edge API commands for island, GPU, database, serve, and metrics operations."""
    pass


@edge.command(
    epilog="""Examples:

  aitbc edge status

  aitbc --output json edge status"""
)
@click.pass_context
def status(ctx):
    """Get edge status from the local edge API."""
    try:
        client = get_edge_client()
        response = client.get("/v1/gpu/")
        response.raise_for_status()
        status_data = response.json()
        success("Edge Status:")
        output(status_data, resolve_output_format(ctx))
    except NetworkError as e:
        abort(None, f"Network error: {e}")
    except CLIError:
        raise
    except _OPS_ERRORS as e:
        abort(None, f"Error fetching edge status: {e}")


@edge.command(
    epilog="""Examples:

  aitbc edge balance

  aitbc --output json edge balance"""
)
@click.pass_context
def balance(ctx):
    """Get edge wallet balance from the local edge API.

    Not yet implemented: the edge API returns 501; use ``aitbc wallet balance`` instead.
    """
    try:
        client = get_edge_client()
        response = client.get("/v1/edge-gpu/balance")
        response.raise_for_status()
        balance_data = response.json()
        success("Edge Wallet Balance:")
        output(balance_data, resolve_output_format(ctx))
    except NetworkError as e:
        abort(None, f"Network error: {e}")
    except CLIError:
        raise
    except _OPS_ERRORS as e:
        abort(None, f"Error fetching edge balance: {e}")


@edge.command(
    epilog="""Examples:

  aitbc edge transfer --to-address 0x... --amount 100

  aitbc edge transfer --to-address 0x... --amount 100 --note payment"""
)
@click.option("--to-address", "to_address", required=True, help="Destination address.")
@click.option("--amount", "amount", required=True, type=DECIMAL, help="Amount of AIT.")
@click.option("--note", help="Transfer note")
@click.pass_context
def transfer(ctx, to_address: str, amount: Decimal, note: str | None):
    """Transfer edge tokens to another address with an optional note via the local edge API.

    Not yet implemented: the edge API returns 501; use ``aitbc wallet send`` instead.
    """
    try:
        client = get_edge_client()
        transfer_data = {"to_address": to_address, "amount": str(amount)}
        if note:
            transfer_data["note"] = note

        response = client.post("/v1/edge-gpu/transfer", json=transfer_data)
        response.raise_for_status()
        result = response.json()
        success(f"Transfer of {amount} to {to_address} submitted")
        output(result, resolve_output_format(ctx))
    except NetworkError as e:
        abort(None, f"Network error: {e}")
    except CLIError:
        raise
    except _OPS_ERRORS as e:
        abort(None, f"Error executing transfer: {e}")


def _edge_auth_headers() -> dict[str, str]:
    """Bearer header for the edge API (#1205).

    Edge requires a fleet JWT on every /v1 route. Prefer the stored admin
    credential (falls back to the client slot inside get_admin_token) — edge
    node operations are operator actions, and serve-object access is scoped
    to the token's ``sub`` server-side.
    """
    from ..auth import AuthManager, ExpiredAdminToken

    try:
        token = AuthManager().get_admin_token()
    except ExpiredAdminToken as e:
        # #2947: an expired stored credential must refuse cleanly with the
        # re-login hint — letting it escape produced a raw traceback on every
        # edge command, and swallowing it into ``token = None`` would send the
        # request unauthenticated for a bare 401. Note this except clause is
        # level with the _OPS_ERRORS one: CLIError (what abort raises) is in
        # _OPS_ERRORS, so nesting the abort inside that try would swallow the
        # refusal back into an unauthenticated request.
        abort(None, str(e), from_exception=e)
        token = None  # unreachable — abort always raises
    except _OPS_ERRORS:
        token = None
    return {"Authorization": f"Bearer {token}"} if token else {}


def get_edge_client(agent_token: str | None = None):
    """Get Edge API HTTP client.

    ``edge_api_host`` may be a plain host or a full URL (``https://node2...``)
    so the CLI can target a remote edge API as well as the local one.

    ``agent_token`` (#4101) substitutes a wallet-bound agent-session JWT for
    the stored admin credential — paid compute rejects admin tokens with 403.
    """
    config = get_config()
    if config.edge_api_host.startswith(("http://", "https://")):
        base_url = config.edge_api_host.rstrip("/")
    else:
        base_url = f"http://{config.edge_api_host}:{config.edge_api_port}"
    headers = {"Authorization": f"Bearer {agent_token}"} if agent_token else _edge_auth_headers()
    return httpx.Client(base_url=base_url, timeout=30.0, headers=headers)


def _agent_token_wallet_claim(token: str) -> str | None:
    """The ``wallet`` claim on a minted agent JWT, or None when absent/unparseable.

    Only used to *compare* against the signing wallet after minting — the
    token itself is still the server's word; an absent claim keeps the
    legacy accept (edge enforces its own policy downstream).
    """
    payload = jwt_claims(token)
    if not isinstance(payload, dict):
        return None
    wallet = payload.get("wallet")
    return str(wallet) if wallet else None


def _agent_login_candidate(agent_client, candidate: str, address: str, private_key: str) -> tuple[str | None, str]:
    """Try one wallet-bound agent: registry binding + login + JWT wallet-claim match.

    Returns ``(token, "")`` on success or ``(None, reason)`` naming why this
    candidate was skipped (#4163).
    """
    binding_error = check_registry_binding(agent_client, candidate, address, private_key)
    if binding_error:
        return None, f"{candidate}: {binding_error}"
    token = agent_login_token(agent_client, candidate, address, private_key)
    if token is None:
        return None, f"{candidate}: agent login did not issue a token"
    claim_wallet = _agent_token_wallet_claim(token)
    if claim_wallet is not None:
        try:
            claim_mismatch = canonical_address(claim_wallet) != canonical_address(address)
        except (AttributeError, TypeError, ValueError, ImportError):
            claim_mismatch = True
        if claim_mismatch:
            return None, f"{candidate}: minted JWT wallet {claim_wallet} != signing wallet {address}"
    return token, ""


def _resolve_agent_ref(agent_id: str) -> tuple[str, bool]:
    """Resolve an ``--agent-id`` ref to the registered id, as `agent register` does.

    Accepts id, name, or config file via the local agent directory (#4936).
    Returns ``(ref, resolved_locally)``; an unresolvable ref passes through
    raw — it may be a registry id with no local config on this host.
    """
    try:
        agent_data = _load_agent_config(agent_id)
    except ValueError as e:
        abort(None, str(e))
        raise AssertionError("unreachable: abort always raises") from e
    if agent_data is None:
        return agent_id, False
    return str(agent_data.get("agent_id") or agent_id), True


def _paid_compute_agent_token(
    ctx,
    agent_id: str | None,
    wallet_name: str | None,
    password: str | None,
    password_file: str | None,
    password_stdin: bool,
) -> str | None:
    """Mint a wallet-bound agent JWT for paid compute (#4101).

    ``EDGE_REQUIRE_PAYMENT_VERIFICATION`` demands ``user["wallet"]`` — only
    the agent-coordinator login JWT carries it; the stored admin/client token
    gets a bare 403. Returns ``None`` when no signing wallet is configured
    (the caller then sends the normal credential and the server fails closed
    on its own policy). An explicitly configured wallet that cannot mint a
    token aborts loudly instead of degrading to the 403.

    #4163: several agents can be bound to one wallet across the mixed
    coordinator/agent-coordinator registries, and only the first scan hit
    used to be tried — when it minted a JWT whose ``wallet`` claim differed
    from the signing wallet the edge answered a bare 402. Every candidate is
    now tried in order and the minted token's ``wallet`` claim must match
    the signing wallet before it is accepted.
    """
    signing = load_signing_wallet(
        ctx, wallet_name=wallet_name, password=password, password_file=password_file, password_stdin=password_stdin
    )
    if signing is None:
        return None
    address, private_key = signing
    config = get_config()
    agent_client = AITBCHTTPClient(
        base_url=resolve_coordinator_url(),
        timeout=10,
        **auth_client_kwargs(config_key=config.api_key),
    )
    resolved_local = False
    if agent_id:
        agent_id, resolved_local = _resolve_agent_ref(agent_id)
        candidates = [agent_id]
    else:
        candidates = find_agents_by_identity(agent_client, address, strict=True)
    if not candidates:
        abort(None, f"No agent is registered to wallet {address} — pass --agent-id explicitly.")
        raise AssertionError("unreachable")  # abort always raises
    skips: list[str] = []
    token: str | None = None
    used_agent: str | None = None
    for candidate in candidates:
        candidate_token, skip_reason = _agent_login_candidate(agent_client, candidate, address, private_key)
        if candidate_token is None:
            skips.append(skip_reason)
            continue
        token = candidate_token
        used_agent = candidate
        break
    if token is None:
        detail = f"Agent auth unavailable: no agent bound to {address} minted a token for that wallet — " + "; ".join(skips)
        if agent_id and not resolved_local:
            detail += " — if this is a local agent name or config file, check `aitbc agent list`; otherwise pass the registered agent id"
        abort(None, detail)
    if skips:
        warning("Skipped wallet-bound agent candidate(s): " + "; ".join(skips))
    if agent_id is None and len(candidates) > 1:
        info(f"Wallet {address} is bound to {len(candidates)} agents; using {used_agent}")
    return token


@edge.group(
    epilog="""Examples:

  aitbc edge island list

  aitbc edge island get --island-id island-1"""
)
def island():
    """Manage and query edge islands, including join, leave, bridge, and list."""
    pass


@island.command(
    epilog="""Examples:

  aitbc edge island join --island-id island-1 --island-name test --chain-id ait-mainnet --role follower --confirm

  aitbc edge island join --island-id island-1 --island-name hub --chain-id ait-mainnet --role hub --is-hub --confirm"""
)
@click.option("--island-id", "island_id", required=True, help="The Island id.")
@click.option("--island-name", "island_name", required=True, help="The Island name.")
@click.option("--chain-id", "chain_id", required=True, help="The Chain id.")
@click.option("--role", default="compute-provider", help="Island role")
@click.option("--is-hub", is_flag=True, help="Mark as hub node")
@click.option("--confirm", is_flag=True, help="Confirm the write without prompting")
@click.pass_context
def join(ctx, island_id: str, island_name: str, chain_id: str, role: str, is_hub: bool, confirm: bool):
    """Join an island with the given ID, name, chain, and role."""
    if not confirm:
        if not click.confirm(
            f"Join island {island_id} ({island_name}) on the edge service? This writes a record", default=False
        ):
            abort(None, "Join cancelled — no record written.")
    try:
        client = get_edge_client()
        response = client.post(
            "/v1/islands/join",
            json={"island_id": island_id, "island_name": island_name, "chain_id": chain_id, "role": role, "is_hub": is_hub},
        )
        response.raise_for_status()
        result = response.json()

        if result.get("success"):
            success(f"Successfully joined island {island_id}")
            output(result, resolve_output_format(ctx))
        else:
            abort(ctx, f"Failed to join island: {result.get('message', 'Unknown error')}")
    except CLIError:
        raise
    except _OPS_ERRORS as e:
        abort(None, f"Error joining island: {str(e)}")


@island.command(
    epilog="""Examples:

  aitbc edge island leave --island-id island-1"""
)
@click.option("--island-id", "island_id", required=True, help="The Island id.")
@click.pass_context
def leave(ctx, island_id: str):
    """Leave an island by its ID."""
    try:
        client = get_edge_client()
        response = client.post("/v1/islands/leave", json={"island_id": island_id})
        response.raise_for_status()
        result = response.json()

        if result.get("success"):
            success(f"Successfully left island {island_id}")
            output(result, resolve_output_format(ctx))
        elif (result.get("code") or result.get("status")) == "not_member":
            info(result.get("message", f"Not a member of island {island_id}"))
            output(result, resolve_output_format(ctx))
        else:
            abort(ctx, f"Failed to leave island: {result.get('message', 'Unknown error')}")
    except CLIError:
        raise
    except _OPS_ERRORS as e:
        abort(None, f"Error leaving island: {str(e)}")


@island.command(
    name="list",
    epilog="""Examples:

  aitbc edge island list

  aitbc --output json edge island list""",
)
@click.pass_context
def list_islands(ctx):
    """List all registered edge islands and their basic info."""
    try:
        client = get_edge_client()
        response = client.get("/v1/islands/")
        response.raise_for_status()
        result = response.json()

        islands = result.get("islands", [])
        if islands:
            output(islands, resolve_output_format(ctx))
        else:
            info("No islands found")
    except _OPS_ERRORS as e:
        abort(None, f"Error listing islands: {str(e)}")


@island.command(
    epilog="""Examples:

  aitbc edge island get --island-id island-1

  aitbc --output json edge island get --island-id island-1"""
)
@click.option("--island-id", "island_id", required=True, help="The Island id.")
@click.pass_context
def get(ctx, island_id: str):
    """Get details of a specific edge island."""
    try:
        client = get_edge_client()
        response = client.get(f"/v1/islands/{island_id}")
        response.raise_for_status()
        result = response.json()
        output(result, resolve_output_format(ctx))
    except _OPS_ERRORS as e:
        abort(None, f"Error getting island details: {str(e)}")


@island.command(
    epilog="""Examples:

  aitbc edge island bridge --target-island-id island-2

  aitbc --output json edge island bridge --target-island-id island-2"""
)
@click.option("--target-island-id", "target_island_id", required=True, help="The Target island id.")
@click.pass_context
def bridge(ctx, target_island_id: str):
    """Request a bridge to another island."""
    try:
        client = get_edge_client()
        response = client.post("/v1/islands/bridge", json={"target_island_id": target_island_id})
        response.raise_for_status()
        result = response.json()

        if result.get("success"):
            success(f"Bridge request submitted to {target_island_id}")
            output(result, resolve_output_format(ctx))
        elif _is_benign_refusal("bridge", result):
            info(result.get("message", f"Bridge to {target_island_id} already in place"))
            output(result, resolve_output_format(ctx))
        else:
            abort(ctx, f"Failed to request bridge: {result.get('message', 'Unknown error')}")
    except CLIError:
        raise
    except _OPS_ERRORS as e:
        abort(None, f"Error requesting bridge: {str(e)}")


@edge.group(
    epilog="""Examples:

  aitbc edge gpu list-gpus

  aitbc edge gpu get-gpu --gpu-id gpu-1"""
)
def gpu():
    """Manage and query edge GPU resources."""
    pass


@gpu.command(
    epilog="""Examples:

  aitbc edge gpu list-gpus

  aitbc edge gpu list-gpus --edge-optimized --min-memory-gb 16"""
)
@click.option("--architecture", help="Filter by GPU architecture")
@click.option("--edge-optimized", is_flag=True, help="Filter edge-optimized GPUs")
@click.option("--min-memory-gb", type=int, help="Minimum memory in GB")
@click.pass_context
def list_gpus(ctx, architecture: str | None, edge_optimized: bool, min_memory_gb: int | None):
    """List available edge GPUs with optional architecture and memory filters."""
    try:
        client = get_edge_client()
        params: dict[str, str | int | bool] = {}
        if architecture:
            params["architecture"] = architecture
        if edge_optimized:
            params["edge_optimized"] = str(edge_optimized)
        if min_memory_gb:
            params["min_memory_gb"] = str(min_memory_gb)

        response = client.get("/v1/gpu/", params=params)
        response.raise_for_status()
        result = response.json()

        gpus = result.get("gpus", [])
        if gpus:
            output(gpus, resolve_output_format(ctx))
        else:
            info("No GPUs found")
    except _OPS_ERRORS as e:
        abort(None, f"Error listing GPUs: {str(e)}")


@gpu.command(
    epilog="""Examples:

  aitbc edge gpu get-gpu --gpu-id gpu-1

  aitbc --output json edge gpu get-gpu --gpu-id gpu-1"""
)
@click.option("--gpu-id", "gpu_id", required=True, help="The Gpu id.")
@click.pass_context
def get_gpu(ctx, gpu_id: str):
    """Get details of a specific edge GPU."""
    try:
        client = get_edge_client()
        response = client.get(f"/v1/gpu/{gpu_id}")
        response.raise_for_status()
        result = response.json()
        output(result, resolve_output_format(ctx))
    except _OPS_ERRORS as e:
        abort(None, f"Error getting GPU details: {str(e)}")


@gpu.command(
    epilog="""Examples:

  aitbc edge gpu remove-gpu --gpu-id gpu-1"""
)
@click.option("--gpu-id", "gpu_id", required=True, help="The Gpu id.")
def remove_gpu(gpu_id: str):
    """Remove a GPU from the listing."""
    try:
        client = get_edge_client()
        response = client.delete(f"/v1/gpu/{gpu_id}")
        response.raise_for_status()
        result = response.json()
        success(result.get("message", f"GPU {gpu_id} removed"))
    except _OPS_ERRORS as e:
        abort(None, f"Error removing GPU: {str(e)}")


@gpu.command(
    epilog="""Examples:

  aitbc edge gpu scan-gpus --miner-id miner-1

  aitbc --output json edge gpu scan-gpus --miner-id miner-1"""
)
@click.option("--miner-id", "miner_id", required=True, help="The Miner id.")
@click.pass_context
def scan_gpus(ctx, miner_id: str):
    """Scan GPUs for a miner by miner ID."""
    try:
        client = get_edge_client()
        response = client.post("/v1/gpu/scan", json={"miner_id": miner_id})
        response.raise_for_status()
        result = response.json()
        success(f"GPU scan initiated for miner {miner_id}")
        output(result, resolve_output_format(ctx))
    except _OPS_ERRORS as e:
        abort(None, f"Error scanning GPUs: {str(e)}")


@gpu.command(
    epilog="""Examples:

  aitbc edge gpu gpu-metrics --gpu-id gpu-1

  aitbc edge gpu gpu-metrics --gpu-id gpu-1 --limit 50"""
)
@click.option("--gpu-id", "gpu_id", required=True, help="The Gpu id.")
@click.option("--limit", type=int, default=100, help="Number of metrics to return")
@click.pass_context
def gpu_metrics(ctx, gpu_id: str, limit: int):
    """Get metrics for a specific edge GPU."""
    try:
        client = get_edge_client()
        response = client.get(f"/v1/gpu/{gpu_id}/metrics", params={"limit": limit})
        response.raise_for_status()
        result = response.json()
        output(result, resolve_output_format(ctx))
    except _OPS_ERRORS as e:
        abort(None, f"Error getting GPU metrics: {str(e)}")


@edge.group(
    epilog="""Examples:

  aitbc edge database list-dbs

  aitbc edge database init-db --database-id db-1 --island-id island-1 --capacity-gb 100"""
)
def database():
    """Initialize, list, get, delete, and sync edge databases."""
    pass


@database.command(
    epilog="""Examples:

  aitbc edge database init-db --database-id db-1 --island-id island-1 --capacity-gb 100"""
)
@click.option("--database-id", "database_id", required=True, help="The Database id.")
@click.option("--island-id", "island_id", required=True, help="The Island id.")
@click.option("--capacity-gb", "capacity_gb", required=True, type=int, help="The Capacity gb.")
@click.pass_context
def init_db(ctx, database_id: str, island_id: str, capacity_gb: int):
    """Initialize a new edge database on an island."""
    try:
        client = get_edge_client()
        response = client.post(
            "/v1/database/init", json={"database_id": database_id, "island_id": island_id, "capacity_gb": capacity_gb}
        )
        response.raise_for_status()
        result = response.json()

        if result.get("success"):
            success(f"Database {database_id} initialized")
            output(result, resolve_output_format(ctx))
        elif _is_benign_refusal("init_db", result):
            info(result.get("message", f"Database {database_id} already exists"))
            output(result, resolve_output_format(ctx))
        else:
            abort(ctx, f"Failed to initialize database: {result.get('message', 'Unknown error')}")
    except CLIError:
        raise
    except _OPS_ERRORS as e:
        abort(None, f"Error initializing database: {str(e)}")


@database.command(
    epilog="""Examples:

  aitbc edge database list-dbs

  aitbc edge database list-dbs --island-id island-1"""
)
@click.option("--island-id", help="Filter by island ID")
@click.pass_context
def list_dbs(ctx, island_id: str | None):
    """List edge databases, optionally filtered by island."""
    try:
        client = get_edge_client()
        params = {}
        if island_id:
            params["island_id"] = island_id

        response = client.get("/v1/database/", params=params)
        response.raise_for_status()
        result = response.json()

        databases = result.get("databases", [])
        if databases:
            output(databases, resolve_output_format(ctx))
        else:
            info("No databases found")
    except _OPS_ERRORS as e:
        abort(None, f"Error listing databases: {str(e)}")


@database.command(
    epilog="""Examples:

  aitbc edge database get-db --database-id db-1

  aitbc --output json edge database get-db --database-id db-1"""
)
@click.option("--database-id", "database_id", required=True, help="The Database id.")
@click.pass_context
def get_db(ctx, database_id: str):
    """Get details of a specific edge database."""
    try:
        client = get_edge_client()
        response = client.get(f"/v1/database/{database_id}")
        response.raise_for_status()
        result = response.json()
        output(result, resolve_output_format(ctx))
    except _OPS_ERRORS as e:
        abort(None, f"Error getting database details: {str(e)}")


@database.command(
    epilog="""Examples:

  aitbc edge database delete-db --database-id db-1"""
)
@click.option("--database-id", "database_id", required=True, help="The Database id.")
def delete_db(database_id: str):
    """Delete an edge database by its ID."""
    try:
        client = get_edge_client()
        response = client.delete(f"/v1/database/{database_id}")
        response.raise_for_status()
        result = response.json()
        success(result.get("message", f"Database {database_id} deleted"))
    except _OPS_ERRORS as e:
        abort(None, f"Error deleting database: {str(e)}")


@database.command(
    epilog="""Examples:

  aitbc edge database sync-db --database-id db-1"""
)
@click.option("--database-id", "database_id", required=True, help="The Database id.")
@click.pass_context
def sync_db(ctx, database_id: str):
    """Sync an edge database by its ID."""
    try:
        client = get_edge_client()
        response = client.post(f"/v1/database/{database_id}/sync")

        # V23-17: edge sync is not implemented and answers 501. Surface the server's
        # explanation rather than letting raise_for_status turn it into a bare status line.
        if response.status_code == 501:
            abort(None, response.json().get("detail", "Edge database sync is not implemented"))

        response.raise_for_status()
        result = response.json()

        if not result.get("success"):
            abort(ctx, f"Failed to sync database: {result.get('message', 'Unknown error')}")

        # A simulated response must not be reported as a completed sync. The service
        # labels it; repeating "synced" here would discard the label one layer up.
        if result.get("simulated"):
            warning(f"Database {database_id}: {result.get('message', 'simulated sync, no data transferred')}")
        else:
            success(f"Database {database_id} synced")
        output(result, resolve_output_format(ctx))
    except CLIError:
        raise
    except _OPS_ERRORS as e:
        abort(None, f"Error syncing database: {e}", from_exception=e)


@edge.group(
    epilog="""Examples:

  aitbc edge serve list-requests

  aitbc edge serve submit-request --gpu-id gpu-1 --model-name model-1 --input-data '{"x":1}'"""
)
def serve():
    """Submit, list, cancel, and retrieve edge compute requests."""
    pass


@serve.command(
    epilog="""Examples:

  aitbc edge serve submit-request --gpu-id gpu-1 --model-name model-1 --input-data '{"x":1}'

  aitbc edge serve submit-request --gpu-id gpu-1 --model-name model-1 --input-data '{"x":1}' --priority high --job-id job-123

  aitbc edge serve submit-request --gpu-id gpu-1 --model-name model-1 --input-data '{"x":1}' --job-id job-123 --wallet mywallet --password-stdin"""
)
@click.option("--gpu-id", "gpu_id", required=True, help="The Gpu id.")
@click.option("--model-name", "model_name", required=True, help="The Model name.")
@click.option("--input-data", "input_data", required=True, help="The Input data.")
@click.option("--priority", default="normal", help="Request priority")
@click.option("--job-id", "job_id", default=None, help="Job ID for edge servers that verify escrow")
@click.option("--escrow-id", "escrow_id", default=None, help="Legacy escrow ID for payment verification")
@click.option(
    "--wallet",
    "wallet_name",
    default=None,
    envvar="AITBC_DEFAULT_WALLET",
    help="Signing wallet bound to the paying agent — mints a wallet-bound agent JWT "
    "that paid compute accepts (#4101); omit for the stored admin credential",
)
@click.option(
    "--agent-id",
    "agent_id",
    default=None,
    help="Agent id, name, or config file for the wallet-bound login (resolved from the wallet when omitted)",
)
@wallet_password_options
@click.pass_context
def submit_request(
    ctx,
    gpu_id: str,
    model_name: str,
    input_data: str,
    priority: str,
    job_id: str | None,
    escrow_id: str | None,
    wallet_name: str | None,
    agent_id: str | None,
    password: str | None,
    password_file: str | None,
    password_stdin: bool,
):
    """Submit a compute request to a GPU with model name and input data."""
    try:
        import json

        body: dict[str, Any] = {
            "gpu_id": gpu_id,
            "model_name": model_name,
            "input_data": json.loads(input_data),
            "priority": priority,
        }
        if job_id:
            body["job_id"] = job_id
        if escrow_id:
            body["escrow_id"] = escrow_id

        agent_token = _paid_compute_agent_token(ctx, agent_id, wallet_name, password, password_file, password_stdin)
        client = get_edge_client(agent_token=agent_token)
        response = client.post("/v1/serve/requests", json=body)
        response.raise_for_status()
        result = response.json()

        if result.get("success"):
            success(f"Compute request {result.get('request_id')} submitted")
            output(result, resolve_output_format(ctx))
        else:
            abort(ctx, f"Failed to submit request: {result.get('message', 'Unknown error')}")
    except CLIError:
        raise
    except _OPS_ERRORS as e:
        abort(None, f"Error submitting compute request: {str(e)}")


@serve.command(
    epilog="""Examples:

  aitbc edge serve list-requests

  aitbc edge serve list-requests --gpu-id gpu-1 --status pending"""
)
@click.option("--gpu-id", help="Filter by GPU ID")
@click.option("--status", help="Filter by status")
@click.pass_context
def list_requests(ctx, gpu_id: str | None, status: str | None):
    """List compute requests, optionally filtered by GPU and status."""
    try:
        client = get_edge_client()
        params = {}
        if gpu_id:
            params["gpu_id"] = gpu_id
        if status:
            params["status"] = status

        response = client.get("/v1/serve/requests", params=params)
        response.raise_for_status()
        result = response.json()

        requests = result.get("requests", [])
        if requests:
            output(requests, resolve_output_format(ctx))
        else:
            info("No requests found")
    except _OPS_ERRORS as e:
        abort(None, f"Error listing requests: {str(e)}")


@serve.command(
    epilog="""Examples:

  aitbc edge serve get-request --request-id req-123

  aitbc --output json edge serve get-request --request-id req-123"""
)
@click.option("--request-id", "request_id", required=True, help="The Request id.")
@click.pass_context
def get_request(ctx, request_id: str):
    """Get details of a specific compute request."""
    try:
        client = get_edge_client()
        response = client.get(f"/v1/serve/requests/{request_id}")
        response.raise_for_status()
        result = response.json()
        output(result, resolve_output_format(ctx))
    except _OPS_ERRORS as e:
        abort(None, f"Error getting request details: {str(e)}")


@serve.command(
    epilog="""Examples:

  aitbc edge serve cancel-request --request-id req-123"""
)
@click.option("--request-id", "request_id", required=True, help="The Request id.")
def cancel_request(request_id: str):
    """Cancel a compute request by its ID."""
    try:
        client = get_edge_client()
        response = client.post(f"/v1/serve/requests/{request_id}/cancel")
        response.raise_for_status()
        result = response.json()
        success(result.get("message", f"Request {request_id} cancelled"))
    except _OPS_ERRORS as e:
        abort(None, f"Error cancelling request: {str(e)}")


@serve.command(
    epilog="""Examples:

  aitbc edge serve get-result --request-id req-123

  aitbc --output json edge serve get-result --request-id req-123"""
)
@click.option("--request-id", "request_id", required=True, help="The Request id.")
@click.pass_context
def get_result(ctx, request_id: str):
    """Get the result of a compute request by its ID."""
    try:
        client = get_edge_client()
        response = client.get(f"/v1/serve/requests/{request_id}/result")
        response.raise_for_status()
        result = response.json()
        output(result, resolve_output_format(ctx))
    except _OPS_ERRORS as e:
        abort(None, f"Error getting result: {str(e)}")


@edge.group(
    epilog="""Examples:

  aitbc edge metrics list-metrics

  aitbc edge metrics record --gpu-id gpu-1 --metrics '{"temp":60}'"""
)
def metrics():
    """Record, list, get, and delete edge GPU metrics."""
    pass


@metrics.command(
    epilog="""Examples:

  aitbc edge metrics record --gpu-id gpu-1 --metrics '{"temperature":60}'

  aitbc edge metrics record --gpu-id gpu-1 --metrics '{"memory_used":1024}'"""
)
@click.option("--gpu-id", "gpu_id", required=True, help="The Gpu id.")
@click.option("--metrics", "metrics", required=True, help="The Metrics.")
@click.pass_context
def record(ctx, gpu_id: str, metrics: str):
    """Record metrics for a GPU as a JSON object."""
    try:
        import json

        client = get_edge_client()
        response = client.post("/v1/metrics/", json={"gpu_id": gpu_id, "metrics": json.loads(metrics)})
        response.raise_for_status()
        result = response.json()

        if result.get("success"):
            success(f"Metrics {result.get('metric_id')} recorded")
            output(result, resolve_output_format(ctx))
        else:
            abort(ctx, f"Failed to record metrics: {result.get('message', 'Unknown error')}")
    except CLIError:
        raise
    except _OPS_ERRORS as e:
        abort(None, f"Error recording metrics: {str(e)}")


@metrics.command(
    epilog="""Examples:

  aitbc edge metrics list-metrics

  aitbc edge metrics list-metrics --gpu-id gpu-1 --limit 50"""
)
@click.option("--gpu-id", help="Filter by GPU ID")
@click.option("--limit", type=int, default=100, help="Number of metrics to return")
@click.pass_context
def list_metrics(ctx, gpu_id: str | None, limit: int):
    """List edge metrics, optionally filtered by GPU."""
    try:
        client = get_edge_client()
        params: dict[str, str | int | None] = {"limit": limit}
        if gpu_id:
            params["gpu_id"] = gpu_id

        response = client.get("/v1/metrics/", params=params)
        response.raise_for_status()
        result = response.json()

        metrics = result.get("metrics", [])
        if metrics:
            output(metrics, resolve_output_format(ctx))
        else:
            info("No metrics found")
    except _OPS_ERRORS as e:
        abort(None, f"Error listing metrics: {str(e)}")


@metrics.command(
    epilog="""Examples:

  aitbc edge metrics get-metric --metric-id metric-123

  aitbc --output json edge metrics get-metric --metric-id metric-123"""
)
@click.option("--metric-id", "metric_id", required=True, help="The Metric id.")
@click.pass_context
def get_metric(ctx, metric_id: str):
    """Get details of a specific edge metric."""
    try:
        client = get_edge_client()
        response = client.get(f"/v1/metrics/{metric_id}")
        response.raise_for_status()
        result = response.json()
        output(result, resolve_output_format(ctx))
    except _OPS_ERRORS as e:
        abort(None, f"Error getting metric details: {str(e)}")


@metrics.command(
    epilog="""Examples:

  aitbc edge metrics delete-metric --metric-id metric-123"""
)
@click.option("--metric-id", "metric_id", required=True, help="The Metric id.")
def delete_metric(metric_id: str):
    """Delete an edge metric by its ID."""
    try:
        client = get_edge_client()
        response = client.delete(f"/v1/metrics/{metric_id}")
        response.raise_for_status()
        result = response.json()
        success(result.get("message", f"Metric {metric_id} deleted"))
    except _OPS_ERRORS as e:
        abort(None, f"Error deleting metric: {str(e)}")
