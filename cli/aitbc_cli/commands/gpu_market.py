"""
Local GPU service commands for hardware management
"""

import json
from decimal import Decimal, InvalidOperation

import click
import httpx

from aitbc.exceptions import AITBCError
from ..config import get_config
from ..utils import info, output, success
from ..utils.error_handling import CLIError, abort
from ..utils.http_client import AITBCHTTPClient, NetworkError, loopback_service_hint

# Expected failure surface for the command handlers below: filesystem/JSON,
# data-shape, runtime, optional-dependency imports, HTTP-client errors and
# both error hierarchies (CLIError, aitbc_errors.AITBCError). RuntimeError
# covers generic runtime failures; abort() raises CLIError (already listed),
# preserving the previous re-abort behaviour. BaseExceptions still propagate
# (#1864).
_OPS_ERRORS = (
    OSError,
    ValueError,
    KeyError,
    TypeError,
    AttributeError,
    RuntimeError,
    ImportError,
    CLIError,
    AITBCError,
    httpx.HTTPError,
)


@click.group(
    epilog="""Examples:

  aitbc gpu discover

  aitbc gpu register --gpu-id gpu-1"""
)
def gpu():
    """Manage local GPUs: discover, register, unregister, update, and list GPU resources."""
    pass


def _gpu_hint(config) -> str:
    """Loopback hint suffix for GPU-service failures (CLI-LOOPBACK-1)."""
    return loopback_service_hint(getattr(config, "gpu_service_url", ""), "GPU")


def _price_per_hour(raw: object) -> Decimal:
    """Validated price from a JSON scalar or a ``{"price_per_hour": N}`` object (#2564).

    Rejects non-numeric values (``Decimal`` raises ``InvalidOperation``,
    not ``ValueError``), NaN/Infinity, negatives, and dicts with no
    ``price_per_hour`` key — all of which used to reach the service.
    """
    if isinstance(raw, dict):
        if "price_per_hour" not in raw:
            raise ValueError("pricing JSON has no 'price_per_hour' key")
        raw = raw["price_per_hour"]
    try:
        price = Decimal(str(raw))
    except (InvalidOperation, ValueError, TypeError) as e:
        raise ValueError(f"Invalid pricing value: {raw!r}") from e
    if not price.is_finite() or price < 0:
        raise ValueError("pricing must be a finite, non-negative number")
    return price


@gpu.command(
    epilog="""Examples:

  aitbc gpu discover

  aitbc gpu discover --output json"""
)
@click.pass_context
def discover(ctx):
    """Auto-discover local GPU specifications using nvidia-smi."""
    try:
        config = get_config()
        http_client = AITBCHTTPClient(base_url=config.gpu_service_url, timeout=10, api_key=config.gpu_api_key)
        result = http_client.get("/v1/gpu/discover")
        success("GPU discovery completed")
        output(result, ctx.obj.get("output_format", "table"))
    except NetworkError as e:
        abort(ctx, f"Network error: {e}{_gpu_hint(config)}", from_exception=e)
    except _OPS_ERRORS as e:
        abort(ctx, f"Error discovering GPUs: {e}", from_exception=e)


@gpu.command(
    epilog="""Examples:

  aitbc gpu register --gpu-id gpu-1

  aitbc gpu register --gpu-id gpu-1 --specs '{"model":"A100"}'"""
)
@click.option("--gpu-id", "gpu_id", required=True, help="The Gpu id.")
@click.option("--specs", help="GPU specifications (JSON string) - auto-discovered if not provided")
@click.pass_context
def register(ctx, gpu_id: str, specs: str | None):
    """Register a GPU with the local GPU service, optionally with JSON specs."""
    config = get_config()

    try:
        http_client = AITBCHTTPClient(base_url=config.gpu_service_url, timeout=10, api_key=config.gpu_api_key)

        gpu_data = {"gpu_id": gpu_id}

        if specs:
            try:
                gpu_data["specs"] = json.loads(specs)
            except json.JSONDecodeError:
                abort(ctx, "Invalid JSON specifications")
        result = http_client.post("/v1/gpu/register", json=gpu_data)
        success(f"GPU {gpu_id} registered successfully")
        output(result, ctx.obj.get("output_format", "table"))
    except NetworkError as e:
        abort(ctx, f"Network error: {e}{_gpu_hint(config)}", from_exception=e)
    except _OPS_ERRORS as e:
        abort(ctx, f"Error registering GPU: {e}", from_exception=e)


@gpu.command(
    epilog="""Examples:

  aitbc gpu unregister --gpu-id gpu-1"""
)
@click.option("--gpu-id", "gpu_id", required=True, help="The Gpu id.")
@click.pass_context
def unregister(ctx, gpu_id: str):
    """Unregister or delete a GPU from the local GPU service.

    Local only: it does not touch the blockchain. To take an on-chain GPU
    registration out of service, use `aitbc gpu-onchain deregister`.
    """
    config = get_config()

    try:
        http_client = AITBCHTTPClient(base_url=config.gpu_service_url, timeout=10, api_key=config.gpu_api_key)
        result = http_client.delete(f"/v1/gpu/{gpu_id}")
        success(f"GPU {gpu_id} unregistered successfully")
        output(result, ctx.obj.get("output_format", "table"))
    except NetworkError as e:
        abort(ctx, f"Network error: {e}{_gpu_hint(config)}", from_exception=e)
    except _OPS_ERRORS as e:
        abort(ctx, f"Error unregistering GPU: {e}", from_exception=e)


@gpu.command(
    epilog="""Examples:

  aitbc gpu update --gpu-id gpu-1 --pricing '{"price_per_hour":10}'

  aitbc gpu update --gpu-id gpu-1 --status offline"""
)
@click.option("--gpu-id", "gpu_id", required=True, help="The Gpu id.")
@click.option("--pricing", help="Updated pricing model (JSON string)")
@click.option("--status", help="Update GPU status")
@click.pass_context
def update(ctx, gpu_id: str, pricing: str | None, status: str | None):
    """Update GPU registration with new pricing or status."""
    config = get_config()

    try:
        http_client = AITBCHTTPClient(base_url=config.gpu_service_url, timeout=10, api_key=config.gpu_api_key)

        update_data = {}

        if pricing:
            try:
                pricing_data = json.loads(pricing)
            except json.JSONDecodeError:
                # Not JSON — treat the whole value as a bare number.
                pricing_data = pricing
            try:
                update_data["price_per_hour"] = str(_price_per_hour(pricing_data))
            except ValueError as e:
                abort(ctx, str(e))
        if status:
            update_data["status"] = status

        if not update_data:
            abort(ctx, "No updates provided. Specify --pricing or --status")
        result = http_client.put(f"/v1/gpu/{gpu_id}", json=update_data)
        success(f"GPU {gpu_id} updated successfully")
        output(result, ctx.obj.get("output_format", "table"))
    except NetworkError as e:
        abort(ctx, f"Network error: {e}{_gpu_hint(config)}", from_exception=e)
    except _OPS_ERRORS as e:
        abort(ctx, f"Error updating GPU: {e}", from_exception=e)


@gpu.command(
    epilog="""Examples:

  aitbc gpu list-gpus

  aitbc gpu list-gpus --output json"""
)
@click.pass_context
def list_gpus_cmd(ctx):
    """List local registered GPUs from the GPU service."""
    try:
        # Load CLI config
        config = get_config()

        # Query GPU service for registered GPUs
        try:
            http_client = AITBCHTTPClient(base_url=config.gpu_service_url, timeout=10, api_key=config.gpu_api_key)
            response = http_client.get_json("/v1/transactions")
            # The gpu-service returns the transaction list directly, or a dict with
            # an 'error' key when the DB query fails.
            if isinstance(response, dict):
                if "error" in response:
                    abort(ctx, f"GPU service error: {response['error']}")
                    return
                transactions = response.get("transactions", [])
            else:
                transactions = response

            if not transactions:
                info("No registered GPUs found")
                return

            # Format output for GPU registry data
            gpu_data = []
            for gpu in transactions:
                if not isinstance(gpu, dict):
                    continue
                gpu_data.append(
                    {
                        "GPU ID": gpu.get("id"),
                        "Model": gpu.get("model"),
                        "Memory (GB)": gpu.get("memory_gb"),
                        # the gpu service now renders money as a decimal string, so
                        # parse before formatting rather than assuming a JSON number
                        "Price/Hour": f"{Decimal(str(gpu.get('price_per_hour', 0) or 0)):.4f} AIT",
                        "Status": gpu.get("status"),
                        "Region": gpu.get("region") or "N/A",
                        "Miner ID": gpu.get("miner_id", "")[:16] + "...",
                        "Created": gpu.get("created_at", "")[:19] if gpu.get("created_at") else "N/A",
                    }
                )

            output(gpu_data, ctx.obj.get("output_format", "table"), title="Local Registered GPUs")
        except NetworkError as e:
            abort(ctx, f"Network error querying GPU service: {e}", from_exception=e)

    except _OPS_ERRORS as e:
        abort(ctx, f"Error listing GPUs: {str(e)}", from_exception=e)
