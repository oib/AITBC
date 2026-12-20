"""Bridge shared-ledger outbox recovery commands (``aitbc bridge ledger *``).

Wraps the node-RPC ``/bridge/ledger/*`` operator surface delivered by #4881:

- ``GET  /bridge/ledger/outbox/dead-letter`` — list archived outbox rows
- ``POST /bridge/ledger/outbox/dead-letter/{id}/requeue`` — deliberate replay re-admission
- ``POST /bridge/ledger/outbox/dead-letter/{id}/resolve`` — deliberate write-off
- ``POST /bridge/ledger/reconcile`` — status/proof-aware drift sweep

These routes are gated by the node's ``verify_rpc_api_key``
(``BLOCKCHAIN_RPC_API_KEY`` → ``X-API-Key``), so every command resolves the
key like ``contract``/``trade`` do: ``--api-key`` → config/env. The dead-letter
mutations carry the route's ``confirm=true`` contract — the CLI refuses to
send the call without an explicit ``--confirm`` flag.
"""

import click

from ._group import bridge
from ._helpers import _OPS_ERRORS, _abort_ops
from ...utils import output
from ...utils.error_handling import abort
from ...utils.http_client import AITBCHTTPClient


def _resolve_rpc_api_key(api_key: str | None) -> str:
    """Resolve the blockchain RPC API key for the key-gated ledger routes.

    Order: explicit ``--api-key`` → CLI config / ``BLOCKCHAIN_RPC_API_KEY``
    env. Mirrors ``contract._resolve_rpc_api_key`` / ``trade._resolve_rpc_api_key``.
    """
    from ..config import get_config

    key = api_key or get_config().blockchain_rpc_api_key
    if not key:
        raise click.UsageError(
            "Blockchain RPC API key required: pass --api-key or set BLOCKCHAIN_RPC_API_KEY (or config blockchain_rpc_api_key)"
        )
    return key


def _ledger_client(rpc_url: str, api_key: str | None) -> AITBCHTTPClient:
    """Build the key-gated client for ``/bridge/ledger/*`` routes."""
    return AITBCHTTPClient(base_url=rpc_url, timeout=30, api_key=_resolve_rpc_api_key(api_key))


_RPC_URL_OPTION = click.option(
    "--rpc-url",
    default="http://localhost:8202/rpc",
    help="Blockchain RPC URL (the node's /rpc base, same convention as the other bridge commands)",
)
_API_KEY_OPTION = click.option(
    "--api-key",
    "api_key",
    default=None,
    help="Blockchain RPC API key (default: BLOCKCHAIN_RPC_API_KEY env / config blockchain_rpc_api_key)",
)


@bridge.group(
    epilog="""Examples:

  aitbc bridge ledger dead-letters

  aitbc bridge ledger reconcile --limit 50""",
)
def ledger():
    """Shared bridge-ledger outbox inspection and recovery (node RPC)."""
    pass


@ledger.command(
    epilog="""Examples:

  aitbc bridge ledger dead-letters

  aitbc bridge ledger dead-letters --limit 50 --format json""",
)
@click.option("--limit", default=200, type=int, help="Max dead-letter rows (default 200, server-clamped)")
@_RPC_URL_OPTION
@_API_KEY_OPTION
@click.pass_context
def dead_letters(ctx, limit, rpc_url, api_key):
    """List this node's bridge-ledger outbox dead-letter rows (read-only).

    Archived rows carry the failed op payload, attempt count, terminal
    reason, and resolution state. Only UNRESOLVED rows count toward the
    ``bridge_ledger_outbox_dead_pending`` metric — a nonzero list here is
    the operator signal that ledger writes are being refused.
    """
    client = _ledger_client(rpc_url, api_key)
    try:
        result = client.get("/bridge/ledger/outbox/dead-letter", params={"limit": limit})
    except _OPS_ERRORS as e:
        _abort_ops(ctx, "Error listing dead letters", e)
    output(result, ctx.obj.get("output_format", "table") if ctx.obj else "table", title="Bridge Ledger Dead Letters")


@ledger.command(
    epilog="""Examples:

  aitbc bridge ledger requeue --dead-id 12 --confirm

  aitbc bridge ledger requeue --dead-id 12 --confirm --format json""",
)
@click.option("--dead-id", "dead_id", required=True, type=int, help="Dead-letter row id (from `bridge ledger dead-letters`)")
@click.option(
    "--confirm",
    is_flag=True,
    help="Required acknowledgement — requeueing replays the op against the shared ledger",
)
@_RPC_URL_OPTION
@_API_KEY_OPTION
@click.pass_context
def requeue(ctx, dead_id, confirm, rpc_url, api_key):
    """Requeue one dead-lettered ledger op for replay (deliberate action).

    Moves the row back to the outbox with a fresh attempts/TTL clock; the
    normal ``retry_bridge_ledger_outbox`` replay delivers it — nothing
    auto-admits. The route requires ``confirm=true``; this command refuses
    to send the call without ``--confirm``.
    """
    if not confirm:
        abort(ctx, "requeue is a deliberate operator action — pass --confirm to acknowledge")
        return
    client = _ledger_client(rpc_url, api_key)
    try:
        result = client.post(f"/bridge/ledger/outbox/dead-letter/{dead_id}/requeue", json={"confirm": True})
    except _OPS_ERRORS as e:
        _abort_ops(ctx, f"Error requeueing dead letter {dead_id}", e)
    output(result, ctx.obj.get("output_format", "table") if ctx.obj else "table", title="Dead Letter Requeued")


@ledger.command(
    epilog="""Examples:

  aitbc bridge ledger resolve --dead-id 12 --reason 'ledger already shows RELEASED' --confirm

  aitbc bridge ledger resolve --dead-id 12 --confirm --format json""",
)
@click.option("--dead-id", "dead_id", required=True, type=int, help="Dead-letter row id (from `bridge ledger dead-letters`)")
@click.option("--reason", default="", help="Operator justification recorded on the dead-letter row")
@click.option(
    "--confirm",
    is_flag=True,
    help="Required acknowledgement — resolution writes the row off as a terminal non-event",
)
@_RPC_URL_OPTION
@_API_KEY_OPTION
@click.pass_context
def resolve(ctx, dead_id, reason, confirm, rpc_url, api_key):
    """Resolve one dead-lettered ledger op as a terminal write-off.

    Stamps ``resolved_at``/``resolution``/``resolution_reason`` on the row,
    which stays in the store for audit; only unresolved rows count toward
    ``bridge_ledger_outbox_dead_pending``. This is the deliberate answer
    for a monotonic-400 the ledger rejected because a newer status already
    landed — requeueing that row can only dead-letter it again.
    """
    if not confirm:
        abort(ctx, "resolve is a deliberate operator action — pass --confirm to acknowledge")
        return
    client = _ledger_client(rpc_url, api_key)
    try:
        result = client.post(
            f"/bridge/ledger/outbox/dead-letter/{dead_id}/resolve",
            json={"resolution": "write_off", "reason": reason, "confirm": True},
        )
    except _OPS_ERRORS as e:
        _abort_ops(ctx, f"Error resolving dead letter {dead_id}", e)
    output(result, ctx.obj.get("output_format", "table") if ctx.obj else "table", title="Dead Letter Resolved")


@ledger.command(
    epilog="""Examples:

  aitbc bridge ledger reconcile

  aitbc bridge ledger reconcile --limit 50 --timeout-seconds 120""",
)
@click.option("--limit", default=200, type=int, help="Max local rows scanned (default 200, server-capped)")
@click.option(
    "--timeout-seconds",
    "timeout_seconds",
    default=None,
    type=float,
    help="Sweep deadline in seconds (server clamps 5-300, default 60)",
)
@_RPC_URL_OPTION
@_API_KEY_OPTION
@click.pass_context
def reconcile(ctx, limit, timeout_seconds, rpc_url, api_key):
    """Reconcile local bridge rows against the shared ledger (operator sweep).

    Definitive 404s are re-parked, ledger-behind status/proof drift gets its
    ``write_status`` re-parked, ledger-ahead rows repair the stale local row
    in place (``local_status_repaired``; ``failed`` stays a reported
    ``ledger_ahead`` no-op so the source row remains refundable), and
    unreachable rows are counted and never acted on. Dead letters are
    counted, never auto-resolved — recovery stays deliberate via
    ``dead-letters``/``requeue``/``resolve``. ``truncated``/``deadline_hit``
    in the report mean the sweep was incomplete.
    """
    client = _ledger_client(rpc_url, api_key)
    from urllib.parse import urlencode

    query = urlencode({"limit": limit, **({"timeout_seconds": timeout_seconds} if timeout_seconds is not None else {})})
    try:
        result = client.post(f"/bridge/ledger/reconcile?{query}")
    except _OPS_ERRORS as e:
        _abort_ops(ctx, "Error reconciling bridge ledger", e)
    output(result, ctx.obj.get("output_format", "table") if ctx.obj else "table", title="Bridge Ledger Reconcile")
