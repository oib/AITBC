"""Pool hub commands for AITBC CLI"""

import logging
import os

import click

from aitbc.exceptions import AITBCError

from ..utils import output
from ..utils.error_handling import abort
from ..utils.http_client import AITBCHTTPClient, NetworkError, http_error_detail, server_answered_status

logger = logging.getLogger(__name__)

# Expected failure surface for the pool-hub fallbacks below (#1860):
# aitbc error hierarchy plus filesystem and data-shape builtins.
_POOL_HUB_ERRORS = (
    AITBCError,
    OSError,
    ArithmeticError,
    ValueError,
    KeyError,
    TypeError,
    AttributeError,
    RuntimeError,
)

# aitbc-pool-hub.service binds 8210 on the hub. Shop/follower nodes do not run
# it (V23-92), so localhost is only valid when NODE_ROLE=hub.
DEFAULT_POOL_HUB_URL = "http://localhost:8210"


def _default_pool_hub_url() -> str:
    """Resolve the pool-hub URL.

    The pool-hub service runs on the hub (port 8210).  On shop/follower nodes
    we use the public hub path, discovered from HUB_RPC_URL/HUB_DISCOVERY_URL.
    The NODE_ROLE environment variable (set in /etc/aitbc/node.env) lets a hub
    node keep using localhost.
    """
    explicit = os.getenv("POOL_HUB_URL") or os.getenv("HUB_POOL_HUB_URL")
    if explicit:
        return explicit.rstrip("/")

    node_role = os.getenv("NODE_ROLE", "")
    if node_role == "hub" or os.path.exists("/etc/aitbc/node.env") and _is_hub_node():
        return DEFAULT_POOL_HUB_URL

    try:
        from aitbc.config.hub import hub_edge_origin

        origin = hub_edge_origin()
        if origin:
            return f"{origin}/pool-hub"
    # discovery is best-effort; falls back to default URL
    except Exception as e:  # noqa: BLE001
        logger.debug("hub discovery failed, using default pool-hub URL: %s", type(e).__name__)

    return DEFAULT_POOL_HUB_URL


def _is_hub_node() -> bool:
    try:
        with open("/etc/aitbc/node.env") as f:
            for line in f:
                if line.startswith("NODE_ROLE=") and line.strip().split("=", 1)[1].lower() == "hub":
                    return True
    except (OSError, ValueError):
        pass
    return False


def _abort_pool_hub_failure(ctx, e: NetworkError, pool_hub_url: str) -> None:
    """Abort naming the HTTP status when the server answered (#2585).

    A 4xx/5xx is not 'unreachable' — the service responded; only genuine
    transport failures (DNS/TCP/TLS/timeout) earn that word.
    """
    code = server_answered_status(e)
    if code is not None:
        detail = http_error_detail(e)
        suffix = f" — {detail}" if detail else ""
        abort(ctx, f"Pool Hub at {pool_hub_url} answered HTTP {code}{suffix}", from_exception=e)
    abort(ctx, f"Pool Hub at {pool_hub_url} is unreachable: {e}", from_exception=e)


@click.group(
    epilog="""Examples:

  aitbc pool-hub status

  aitbc pool-hub sla"""
)
def pool_hub():
    """Monitor pool hub SLA and check pool hub status."""
    pass


@pool_hub.command(
    epilog="""Examples:

  aitbc pool-hub status

  aitbc pool-hub status --pool-hub-url http://localhost:8210"""
)
@click.option("--pool-hub-url", default=None, help="Pool Hub service URL")
@click.pass_context
def status(ctx, pool_hub_url):
    """Check the pool hub health and status."""
    try:
        pool_hub_url = pool_hub_url or _default_pool_hub_url()
        http_client = AITBCHTTPClient(base_url=pool_hub_url, timeout=10)
        # /api/pools/status is not a route pool-hub serves, and never was; a 404
        # became a NetworkError and was answered with invented numbers (V23-96).
        status = http_client.get("/health")
        output(status, ctx.obj.get("output_format", "table"), title="Pool Hub Status")
    except NetworkError as e:
        _abort_pool_hub_failure(ctx, e, pool_hub_url)
    except _POOL_HUB_ERRORS as e:
        abort(ctx, f"Error getting pool hub status: {e}", from_exception=e)


@pool_hub.command(
    epilog="""Examples:

  aitbc pool-hub sla

  aitbc pool-hub sla --miner node2-gpu-01 --hours 48

  aitbc pool-hub sla --violations --miner node2-gpu-01

  aitbc pool-hub sla --violations --resolved

  aitbc pool-hub sla --pool-hub-url http://localhost:8210"""
)
@click.option("--miner", "miner_id", default=None, help="Show metric history for a specific miner")
@click.option("--hours", default=24, type=click.IntRange(1, 168), show_default=True, help="Metric history window in hours")
@click.option("--violations", is_flag=True, help="List SLA violations instead of the status summary")
@click.option("--resolved", is_flag=True, help="With --violations: list resolved violations (default lists open ones)")
@click.option("--pool-id", help="Specific pool ID")
@click.option("--pool-hub-url", default=None, help="Pool Hub service URL")
@click.pass_context
def sla(ctx, pool_id, miner_id, hours, violations, resolved, pool_hub_url):
    """Monitor pool hub SLA status across miners."""
    # Pool Hub tracks miners, not pools — it has no route that filters SLA by a
    # pool ID.  Rejecting the flag beats accepting it and returning unfiltered
    # data as though it had been applied.
    if pool_id:
        abort(ctx, "Pool Hub reports SLA per miner, not per pool; --pool-id has no effect and is not supported.")
    try:
        pool_hub_url = pool_hub_url or _default_pool_hub_url()
        http_client = AITBCHTTPClient(base_url=pool_hub_url, timeout=10)
        output_format = ctx.obj.get("output_format", "table")
        if violations:
            params: dict = {"resolved": "true" if resolved else "false"}
            if miner_id:
                params["miner_id"] = miner_id
            # GET /v1/sla/violations returns a bare JSON array; get()
            # narrows via expect_object and raises TypeError on non-object
            # bodies (#552).
            rows = http_client.get_json("/v1/sla/violations", params=params)
            output(rows, output_format, title="SLA Violations (resolved)" if resolved else "SLA Violations (open)")
        elif miner_id:
            # GET /v1/sla/metrics/{miner_id} returns a bare JSON array; get()
            # narrows via expect_object and raises TypeError on non-object
            # bodies (#552).
            rows = http_client.get_json(f"/v1/sla/metrics/{miner_id}", params={"hours": hours})
            output(rows, output_format, title=f"SLA metrics: {miner_id} (last {hours}h)")
        else:
            sla_data = http_client.get("/v1/sla/status")
            output(sla_data, output_format, title="SLA Monitor")
    except NetworkError as e:
        _abort_pool_hub_failure(ctx, e, pool_hub_url)
    except _POOL_HUB_ERRORS as e:
        abort(ctx, f"Error monitoring SLA: {e}", from_exception=e)
