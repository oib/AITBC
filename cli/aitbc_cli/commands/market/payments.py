"""Read-only payment lookup for market jobs.

Coordinator-mediated jobs carry a ``job_payments`` ledger row served at
``GET /v1/jobs/{job_id}/payment``. Market-native jobs (``sw_job_*``) never
touch the coordinator — their payment is the on-chain escrow itself — so the
coordinator read 403s on a job that does not exist there (the API refuses
ownership probes with 403 rather than 404, #3974). For those the command
falls back to the chain escrow row, which carries the same money facts:
locked amount, released/refunded legs, settlement tx hashes.
"""

from typing import Any

import click

from ...config import get_config
from ...utils import OUTPUT_FORMAT_OPTION, error, output, resolve_output_format
from ...utils.http_client import AITBCHTTPClient, http_error_detail, http_response_status

from ._group import market
from .escrow import (
    _client_auth_kwargs,
    _coordinator_base_url,
    _ESCROW_CLI_ERRORS,
    _get_blockchain_rpc_url,
    _get_rpc_client,
    _hub_base_url,
)
from ...utils.error_handling import abort


def _chain_escrow_row(job_id: str) -> dict[str, Any] | None:
    """On-chain escrow row for ``job_id``, or None when no node knows it.

    Same probe order as ``market escrow status``: local RPC first, hub
    fallback — a customer node's escrow table can lag the chain the hub
    serves. Errors are swallowed per-host exactly like there: a missing row
    on one host still lets the other answer.
    """
    config = get_config()
    bases = dict.fromkeys(b for b in (_get_blockchain_rpc_url(config), _hub_base_url(config)) if b)
    for base in bases:
        client = _get_rpc_client(config, base, timeout=10)
        try:
            row = client.get(f"/rpc/escrow/{job_id}")
            if row:
                return row
        except _ESCROW_CLI_ERRORS:
            continue
        finally:
            client.close()
    return None


def _chain_payment_view(job_id: str, row: dict[str, Any]) -> dict[str, Any]:
    """Payment-shaped view of a chain escrow row for market-native jobs."""
    view = dict(row)
    view["source"] = "chain_escrow"
    view["note"] = "market-native job — no coordinator payment exists; this is the on-chain escrow"
    return view


@market.command(
    name="payment",
    epilog="""Examples:

  aitbc market payment --job-id job-123

  aitbc market payment --job-id sw_job_20261203192536_d5c40be43132a560

  aitbc market payment --payment-id pay-456 --output json""",
)
@click.option("--job-id", "job_id", default=None, help="Coordinator or market-native (sw_job_*) job ID")
@click.option("--payment-id", "payment_id", default=None, help="Payment record ID")
@OUTPUT_FORMAT_OPTION
@click.pass_context
def payment(ctx, job_id: str | None, payment_id: str | None, output_format: str):
    """Show the payment record for a job or payment ID.

    Read-only view of the coordinator's ``job_payments`` ledger. The API
    scopes the read to the caller's own jobs — a 403 means the stored client
    credential does not own this job, not that the payment is missing.
    Market-native jobs (``sw_job_*``) have no coordinator row; for those the
    command falls back to the on-chain escrow, which is where their payment
    lives.
    """
    if bool(job_id) == bool(payment_id):
        raise click.ClickException("Pass exactly one of --job-id or --payment-id")
    output_format = resolve_output_format(ctx, output_format)
    auth_kwargs = _client_auth_kwargs(ctx)
    if not auth_kwargs:
        error("No client token — run `aitbc auth login --wallet <name>` first (admin or the job's client).")
        raise click.Abort()
    client = AITBCHTTPClient(
        base_url=_coordinator_base_url(ctx),
        timeout=15,
        **auth_kwargs,
    )
    path = f"/v1/jobs/{job_id}/payment" if job_id else f"/v1/payments/{payment_id}"
    try:
        result = client.get(path)
    except Exception as exc:
        status = http_response_status(exc)
        detail = http_error_detail(exc)
        if job_id and status in (403, 404):
            # #3974: sw_job_* escrows never exist on the coordinator — the
            # 403 is the ownership probe's refusal shape for a job that is
            # simply not there, not an auth failure. The money is the chain
            # escrow; serve that instead of a misleading error.
            row = _chain_escrow_row(job_id)
            if row:
                output(
                    _chain_payment_view(job_id, row),
                    output_format,
                    title=f"Payment: {job_id}",
                )
                return
            msg = (
                f"HTTP {status} from coordinator ({detail or 'not authorized'}) and no on-chain escrow found for "
                f"{job_id} — not a job this wallet can read"
            )
        elif status == 403:
            msg = f"HTTP 403: the stored credential does not own this job's payment ({detail or 'not authorized'})."
        elif status == 404:
            abort(None, "No payment found (404).")
        elif status is not None:
            msg = f"HTTP {status} from coordinator: {detail or exc}"
        else:
            msg = f"Payment query failed: {exc}"
        error(msg)
        raise click.Abort() from exc
    finally:
        client.close()
    output(result, output_format, title=f"Payment: {job_id or payment_id}")
