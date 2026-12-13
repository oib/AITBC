"""Coordinator admin commands scoped to the market payment ledger (B6)."""

from __future__ import annotations

from typing import Any

import click

from ...auth import ExpiredAdminToken
from ...config import get_config
from ...utils import error, info, output, success
from ...utils.error_handling import abort, is_unauthorized
from ...utils.http_client import AITBCHTTPClient, auth_client_kwargs, http_error_detail
from ._group import market
from .escrow import _coordinator_base_url


def _admin_client(ctx) -> AITBCHTTPClient:
    config = get_config()
    base_url = _coordinator_base_url(ctx)
    if not base_url:
        raise click.ClickException("Coordinator URL not configured")
    return AITBCHTTPClient(
        base_url=base_url,
        timeout=config.timeout or 60,
        **auth_client_kwargs(
            ctx.obj.get("api_key") if ctx.obj else None,
            getattr(config, "api_key", None),
            credential="admin",
        ),
    )


def _admin_login_hint() -> str:
    return "Admin JWT required — store one with `aitbc auth login --wallet <admin-wallet> --credential-name admin`."


def _validate_prune_scope(scan_all: bool, job_ids: tuple[str, ...]) -> None:
    if scan_all and job_ids:
        raise click.ClickException("Use --job-id or --all, not both")
    if not scan_all and not job_ids:
        raise click.ClickException("Pass at least one --job-id or use --all")


def _confirm_prune_execute(dry_run: bool, yes: bool) -> None:
    if dry_run or yes:
        return
    if not click.confirm(
        "This updates coordinator job_payments rows (bookkeeping only). Continue?",
        default=False,
    ):
        raise click.Abort()


def _post_prune_orphans(ctx, payload: dict[str, Any]) -> dict[str, Any]:
    client = _admin_client(ctx)
    try:
        return client.post("/v1/admin/payments/prune-orphans", json=payload)
    except ExpiredAdminToken as exc:
        abort(ctx, str(exc))
        raise click.Abort() from exc
    except Exception as exc:
        if is_unauthorized(exc):
            error(_admin_login_hint())
        else:
            error(f"prune-orphan-payments failed: {http_error_detail(exc) or exc}")
        raise click.Abort() from exc
    finally:
        client.close()


def _print_prune_result(ctx, result: dict[str, Any], dry_run: bool) -> None:
    fmt = ctx.obj.get("output_format", "table")
    if fmt == "json":
        output(result, "json", title="prune-orphan-payments")
        return

    count_key = "would_mark" if dry_run else "marked"
    planned = result.get(count_key, len(result.get("actions", [])))
    info(f"Scanned jobs: {result.get('scanned_jobs', 0)}")
    info(f"{'Would mark' if dry_run else 'Marked'}: {planned}")
    for action in result.get("actions", []):
        info(
            f"  {action.get('payment_id')[:12]}… "
            f"{action.get('old_status')} -> {action.get('new_status')} "
            f"(job {action.get('job_id')[:12]}…, canonical {action.get('canonical_payment_id', '')[:12]}…)"
        )
    for skip in result.get("skipped", []):
        info(f"  skipped {skip.get('job_id', '?')}: {skip.get('reason')}")
    if not dry_run and planned:
        success(f"Marked {planned} displaced payment row(s).")
    elif dry_run and planned:
        success(f"Dry-run: {planned} row(s) would be marked — re-run with --execute to apply.")


@market.group("admin")
def market_admin():
    """Coordinator admin operations for market payment hygiene."""


@market_admin.command("miners")
@click.option("--format", "output_format", type=click.Choice(["table", "json"]), default=None, help="Output format")
@click.pass_context
def list_coordinator_miners(ctx, output_format: str | None):
    """List coordinator-registered miners (``Miner.id`` rows).

    ``provider_id`` for ``aitbc bond``/eligibility flows is this ``miner_id``
    field — not the payout wallet or node id (#4625). Requires an admin JWT.
    """
    client = _admin_client(ctx)
    try:
        result = client.get("/v1/admin/miners")
    except ExpiredAdminToken as exc:
        abort(ctx, str(exc))
        raise click.Abort() from exc
    except Exception as exc:
        if is_unauthorized(exc):
            error(_admin_login_hint())
        else:
            error(f"miner list failed: {http_error_detail(exc) or exc}")
        raise click.Abort() from exc
    finally:
        client.close()

    fmt = output_format or (ctx.obj.get("output_format", "table") if ctx.obj else "table")
    rows = [
        {
            "miner_id": m.get("miner_id"),
            "status": m.get("status"),
            "region": m.get("region"),
            "inflight": m.get("inflight"),
            "concurrency": m.get("concurrency"),
            "jobs_completed": m.get("jobs_completed"),
            "last_heartbeat": m.get("last_heartbeat"),
        }
        for m in (result or {}).get("items", [])
    ]
    output(rows, fmt, title="Coordinator Miners")


@market_admin.command("prune-orphan-payments")
@click.option("--job-id", "job_ids", multiple=True, help="Job id to inspect (repeatable).")
@click.option("--all", "scan_all", is_flag=True, help="Scan jobs with multiple payment rows (bounded).")
@click.option("--limit", default=100, show_default=True, help="Max jobs when using --all.")
@click.option(
    "--dry-run/--execute",
    default=True,
    show_default=True,
    help="Dry-run lists planned marks; --execute applies them.",
)
@click.option("--yes", "-y", is_flag=True, help="Skip confirmation prompt for --execute.")
@click.pass_context
def prune_orphan_payments(
    ctx,
    job_ids: tuple[str, ...],
    scan_all: bool,
    limit: int,
    dry_run: bool,
    yes: bool,
):
    """Mark displaced ``job_payments`` siblings terminal (not ``job.payment_id``).

    Requires the job's canonical payment and on-chain escrow to already be
    settled. Never changes chain state. Default is dry-run.
    """
    _validate_prune_scope(scan_all, job_ids)
    _confirm_prune_execute(dry_run, yes)

    payload: dict[str, Any] = {
        "scan_all": scan_all,
        "limit": limit,
        "execute": not dry_run,
    }
    if job_ids:
        payload["job_ids"] = list(job_ids)

    result = _post_prune_orphans(ctx, payload)
    _print_prune_result(ctx, result, dry_run)
