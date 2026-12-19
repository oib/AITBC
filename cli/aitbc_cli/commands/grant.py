"""Grant proposal CLI commands."""

from __future__ import annotations

import os

import click
import httpx

from aitbc.exceptions import AITBCError
from ..config import get_config
from ..utils import NONEMPTY, output, resolve_output_format
from ..utils.http_client import AITBCHTTPClient, NetworkError, auth_client_kwargs, service_root_url
from ..utils.error_handling import CLIError, abort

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

COORDINATOR_API_URL = "http://localhost:8203"


def _get_client(ctx: click.Context | None = None, url: str | None = None) -> AITBCHTTPClient:
    """Create an authenticated HTTP client for the configured coordinator API."""
    config = get_config()
    ctx_obj = ctx.obj if ctx is not None and isinstance(ctx.obj, dict) else {}
    base_url: str = service_root_url(
        url or ctx_obj.get("url") or os.getenv("COORDINATOR_API_URL") or config.coordinator_api_url,
        COORDINATOR_API_URL,
    )
    return AITBCHTTPClient(
        base_url=base_url,
        timeout=30,
        **auth_client_kwargs(ctx_obj.get("api_key"), config.api_key),
    )


@click.group(
    epilog="""Examples:

  aitbc grant create --developer-id dev-1 --title 'AI SDK' --requested-amount 1000

  aitbc grant vote --grant-id grant-123 --vote for"""
)
def grant():
    """Create, vote on, and disburse funds from DAO grant proposals."""
    pass


@grant.command(
    epilog="""Examples:

  aitbc grant create --developer-id dev-1 --title 'AI SDK' --requested-amount 1000

  aitbc grant create --developer-id dev-1 --title 'AI SDK' --description 'Improve SDK' --requested-amount 1000 --voting-days 14"""
)
@click.option(
    "--developer-id", default=None, help="Deprecated — ignored; the proposal binds to your authenticated principal (#2356)"
)
@click.option("--title", required=True, help="Grant title")
@click.option("--description", default="", help="Grant description")
@click.option("--requested-amount", required=True, help="Requested amount as decimal string")
@click.option("--voting-days", type=int, default=7, help="Voting period in days")
@click.option("--format", type=click.Choice(["table", "json"]), default=None, help="Output format")
@click.pass_context
def create(
    ctx,
    developer_id: str | None,
    title: str,
    description: str,
    requested_amount: str,
    voting_days: int,
    format: str,
):
    """Create a new DAO grant proposal."""
    if developer_id:
        # #2356: the coordinator binds developer_id to the caller's auth
        # principal (#1071) — the flag used to be required yet silently
        # ignored, so grants filtered by the arg came back empty.
        click.echo(
            "Warning: --developer-id is ignored — the grant binds to your "
            "authenticated principal. Filter later with 'grant list "
            "--developer-id <your-principal>'.",
            err=True,
        )
    try:
        client = _get_client(ctx)
        payload = {
            "developer_id": developer_id or "",
            "title": title,
            "description": description,
            "requested_amount": requested_amount,
            "voting_days": voting_days,
        }
        result = client.post("/v1/grants", json=payload)
        output(result, resolve_output_format(ctx, format))
    except NetworkError as e:
        abort(None, f"Network error: {e}")
    except _OPS_ERRORS as e:
        abort(None, f"Error creating grant: {e}")


@grant.command(
    "list",
    epilog="""Examples:

  aitbc grant list

  aitbc grant list --status active --developer-id dev-1 --limit 50""",
)
@click.option("--status", default=None, help="Filter by status")
@click.option("--developer-id", default=None, help="Filter by developer ID")
@click.option("--limit", type=int, default=100, help="Maximum number of grants")
@click.option("--offset", type=int, default=0, help="Offset for pagination")
@click.option("--format", type=click.Choice(["table", "json"]), default=None, help="Output format")
@click.pass_context
def list_grants(
    ctx,
    status: str | None,
    developer_id: str | None,
    limit: int,
    offset: int,
    format: str,
):
    """List DAO grant proposals with optional status, developer, and pagination filters."""
    try:
        client = _get_client(ctx)
        params: dict[str, str | int] = {"limit": limit, "offset": offset}
        if status:
            params["status"] = status
        if developer_id:
            params["developer_id"] = developer_id
        # GET /v1/grants returns a bare JSON array; get() narrows via
        # expect_object and raises TypeError on non-object bodies (#552).
        result = client.get_json("/v1/grants", params=params)
        output(result, resolve_output_format(ctx, format))
    except NetworkError as e:
        abort(None, f"Network error: {e}")
    except _OPS_ERRORS as e:
        abort(None, f"Error listing grants: {e}")


@grant.command(
    epilog="""Examples:

  aitbc grant vote --grant-id grant-123 --vote for

  aitbc grant vote --grant-id grant-123 --vote for --voting-power 100"""
)
@click.option("--grant-id", "grant_id", required=True, type=NONEMPTY, help="The Grant id.")
@click.option("--vote", type=click.Choice(["for", "against", "abstain"]), required=True, help="Vote choice")
@click.option(
    "--voting-power", type=float, default=0.0, help="Deprecated — ignored; power comes from your governance profile (#2356)"
)
@click.option("--format", type=click.Choice(["table", "json"]), default=None, help="Output format")
@click.pass_context
def vote(ctx, grant_id: str, vote: str, voting_power: float, format: str):
    """Cast a vote for, against, or abstain on a grant proposal."""
    if voting_power:
        click.echo(
            "Warning: --voting-power is ignored — the coordinator derives voting power from your governance profile.",
            err=True,
        )
    try:
        client = _get_client(ctx)
        result = client.post(f"/v1/grants/{grant_id}/vote", json={"vote": vote, "voting_power": voting_power})
        output(result, resolve_output_format(ctx, format))
    except NetworkError as e:
        abort(None, f"Network error: {e}")
    except _OPS_ERRORS as e:
        abort(None, f"Error voting on grant: {e}")


@grant.command(
    epilog="""Examples:

  aitbc grant disburse --grant-id grant-123

  aitbc grant disburse --grant-id grant-123 --milestone-id ms-1 --amount 500"""
)
@click.option("--grant-id", "grant_id", required=True, type=NONEMPTY, help="The Grant id.")
@click.option("--milestone-id", default=None, help="Milestone to disburse")
@click.option("--amount", default=None, help="Amount to disburse (decimal string)")
@click.option("--format", type=click.Choice(["table", "json"]), default=None, help="Output format")
@click.pass_context
def disburse(ctx, grant_id: str, milestone_id: str | None, amount: str | None, format: str):
    """Disburse funds for a grant or a specific milestone."""
    try:
        client = _get_client(ctx)
        payload = {"milestone_id": milestone_id, "amount": amount}
        result = client.post(
            f"/v1/grants/{grant_id}/disburse",
            json={k: v for k, v in payload.items() if v is not None},
        )
        output(result, resolve_output_format(ctx, format))
    except NetworkError as e:
        abort(None, f"Network error: {e}")
    except _OPS_ERRORS as e:
        abort(None, f"Error disbursing grant: {e}")
