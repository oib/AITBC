"""CLI commands for coin request management."""

import json
import os
import socket
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import cast

import click
import httpx
import requests


def _load_env_file(path: str, override: bool = False):
    # AITBC_SKIP_ENV_FILES lets a process opt out of inheriting the machine's deployed
    # configuration. The test suite sets it in the root conftest, because importing this
    # module puts the hub's real BLOCKCHAIN_RPC_URL, GENESIS_* and AGENT_DB_PATH in front of
    # every test that runs afterwards, and a suite whose results depend on what is deployed
    # on the box is not measuring the code (V23-69).
    if os.getenv("AITBC_SKIP_ENV_FILES"):
        return
    if os.path.exists(path):
        try:
            fh = open(path)
        except OSError:
            return
        with fh as f:
            for line in f:
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    key, value = line.split("=", 1)
                    if override:
                        os.environ[key.strip()] = value.strip()
                    else:
                        os.environ.setdefault(key.strip(), value.strip())


# Load environment variables BEFORE importing storage
# blockchain.env has public URLs (for followers); node.env has localhost (for hub CLI)
# node.env must override blockchain.env
_load_env_file("/etc/aitbc/blockchain.env")
_load_env_file("/etc/aitbc/blockchain-secrets.env")
_load_env_file("/etc/aitbc/node.env", override=True)

from aitbc import coin_request_claims as _coin_claims  # noqa: E402
from aitbc.crypto import TransactionService  # noqa: E402
from aitbc.db import get_db_session, init_db  # noqa: E402
from aitbc.models import CoinRequest, CoinRequestStatus  # noqa: E402
from aitbc.utils import format_ait  # noqa: E402
from aitbc.utils.units import DEFAULT_TX_FEE_UNITS, ait_to_units  # noqa: E402

from aitbc.exceptions import AITBCError  # noqa: E402
from ..utils.agent_signing import signed_request_headers  # noqa: E402
from ..utils.error_handling import CLIError, abort  # noqa: E402
from ..utils.wallet_loader import load_wallet_for_payment  # noqa: E402
from ..utils.wallet_secret import wallet_password_options  # noqa: E402
from ..utils.output import info  # noqa: E402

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


def _agent_api_base() -> str:
    """Where the agent API lives, seen from this node (V23-92).

    `aitbc-agent-coordinator` is a hub-only service — it is not installed on a follower or
    shop node, which reaches the hub's instance instead. So `http://localhost:8107` is the
    wrong default off the hub: nothing listens there, and every notification failed with a
    connection error naming a port the node is correct not to be running.

    The two variable families mean different things, and both are already in use:

    - `AGENT_COORDINATOR_URL` / `HERMES_COORDINATOR_URL` are an *origin*, so the router
      prefix is appended. A hub sets these to its own localhost.
    - `HUB_AGENT_URL` is the hub's *mounted base*, prefix included — the same
      precedence and default `execute` uses when it forwards to the hub.
    """
    local = os.getenv("AGENT_COORDINATOR_URL") or os.getenv("HERMES_COORDINATOR_URL")
    if local:
        return f"{local.rstrip('/')}/api/v1/agent"

    from aitbc.config.hub import hub_agent_url

    hub = hub_agent_url()
    if not hub:
        raise RuntimeError(
            "No hub agent URL configured. Set HUB_AGENT_URL or HUB_DISCOVERY_URL "
            "in /etc/aitbc/blockchain.env or /etc/aitbc/node.env."
        )
    return hub


def _coin_requests_api_base() -> str:
    """Base URL of the coin-request read API — local coordinator or hub.

    Mirrors ``_agent_api_base``'s precedence: an explicitly configured
    coordinator URL wins (that host's ledger is authoritative), otherwise
    the hub's ``/agent`` mount, whose ``/coin-requests`` short alias reaches
    the same router ``/register`` and ``/execute`` already use.
    """
    local = os.getenv("AGENT_COORDINATOR_URL") or os.getenv("HERMES_COORDINATOR_URL")
    if local:
        return f"{local.rstrip('/')}/api/v1/agent/coin-requests"
    from aitbc.config.hub import hub_agent_url

    hub = hub_agent_url()
    if not hub:
        raise RuntimeError(
            "No hub agent URL configured. Set HUB_AGENT_URL or HUB_DISCOVERY_URL "
            "in /etc/aitbc/blockchain.env or /etc/aitbc/node.env."
        )
    return f"{hub}/coin-requests"


def _reads_from_hub() -> bool:
    """Ledger reads come from the hub unless this host holds the ledger (#4412).

    Coin-request ledgers are per-host sqlite files. A configured path —
    ``--db``, ``AGENT_DB_PATH``/``HERMES_DB_PATH``, or a service env file —
    means this host really is the ledger holder (the hub, or a failover
    carrying it); the built-in default means any host's CLI would create a
    private stale copy, so status reads must ask the hub instead.
    """
    from aitbc.db import ledger_is_configured

    return not ledger_is_configured()


def _hub_operator_api_key(ctx) -> str:
    """Operator credential for hub ledger reads — never FOLLOWER_API_KEY.

    The published follower key opens ``/register`` and ``/execute`` only;
    the ledger rows exposed by the read endpoints (every payout wallet,
    amount and audit trail) need a hub-operator credential (#4412).
    """
    api_key = os.getenv("COORDINATOR_API_KEY") or os.getenv("SECRET_KEY")
    if not api_key:
        abort(
            ctx,
            "Reading the coin-request ledger from the hub needs an operator credential: "
            "set COORDINATOR_API_KEY or SECRET_KEY. FOLLOWER_API_KEY cannot read the ledger.",
        )
        return ""
    return api_key


def _hub_ledger_get(ctx, path: str, params: dict | None = None):
    """GET ``<base>/<path>`` from the coin-request read API; None on 404."""
    import httpx

    try:
        base = _coin_requests_api_base()
    except RuntimeError as e:
        abort(ctx, str(e))
        return None
    url = f"{base}/{path.lstrip('/')}" if path else base
    try:
        resp = httpx.get(
            url,
            params=params,
            headers={"x-api-key": _hub_operator_api_key(ctx)},
            timeout=30,
        )
    except CLIError:
        raise
    except httpx.HTTPError as e:
        abort(ctx, f"Hub ledger read failed: {e}", from_exception=e)
        return None
    if resp.status_code == 404:
        return None
    if resp.status_code != 200:
        abort(ctx, f"Hub ledger read failed: {resp.status_code} {resp.text[:300]}")
        return None
    try:
        return resp.json()
    except ValueError:
        abort(ctx, "Hub ledger read returned an unparseable response")
        return None


def send_agent_notification(recipient: str, content: str):
    """Send an agent message notification via Agent Coordinator."""
    try:
        url = f"{_agent_api_base()}/messages/send"
    except RuntimeError as e:
        # Approve/reject already committed; naming the missing config is enough.
        click.echo(f"Error sending notification: {e}")
        return
    agent_id = os.getenv("AGENT_ID", os.getenv("HERMES_AGENT_ID", "cli-admin"))

    # This call sent no credential at all, so it answered 401 anywhere the coordinator was
    # not an unauthenticated localhost (V23-92). FOLLOWER_API_KEY is deliberately not offered
    # here: it is published, and it reaches /register and /execute only (V23-68). Agent
    # messaging is a hub-operator action, so it takes a hub credential or none.
    api_key = os.getenv("COORDINATOR_API_KEY") or os.getenv("SECRET_KEY")

    try:
        response = requests.post(
            url,
            json={
                "sender": agent_id,
                "recipient": recipient,
                "content": {"text": content},
                "message_type": "direct",
                "encrypt": False,
            },
            headers={"x-api-key": api_key} if api_key else {},
            timeout=10,
        )
        if response.status_code == 200:
            click.echo(f"Notification sent to {recipient}")
        elif response.status_code in (401, 403):
            click.echo(f"Notification refused ({response.status_code}) by {url}")
            click.echo("  Agent messaging needs a hub credential; FOLLOWER_API_KEY does not open this route.")
        else:
            click.echo(f"Failed to send notification: {response.status_code} {response.text}")
    except _OPS_ERRORS as e:
        # Naming the URL is the point: the failure used to blame a local port on nodes that
        # have no local agent-coordinator, which read as a broken service rather than config.
        click.echo(f"Error sending notification to {url}: {e}")


@click.group(
    epilog="""Examples:

  aitbc coin-requests list

  aitbc coin-requests show --request-id req-123

  aitbc coin-requests --db /var/lib/aitbc/data/hermes.db list"""
)
@click.option(
    "--db",
    "db_path",
    default=None,
    type=click.Path(dir_okay=False),
    help="Read/write a specific ledger sqlite file instead of the configured AGENT_DB_PATH",
)
@click.pass_context
def coin_requests(ctx, db_path):
    """List, approve, reject, execute, and inspect coin transfer requests."""
    # --db has to land before init_db(): the env var is read when the engine is
    # first created, and a group option is the only point earlier than that.
    # The engine is cached module-level, so an already-built engine (a prior
    # invocation in the same interpreter, e.g. tests) must be dropped or the
    # override silently keeps the old database.
    if db_path:
        os.environ["AGENT_DB_PATH"] = db_path
        from aitbc.db import agent_db

        agent_db._engine = None
        agent_db._SessionLocal = None
    init_db()


def _emit_no_requests(ctx) -> None:
    if ctx is not None and ctx.obj and ctx.obj.get("output_format") == "json":
        click.echo("[]")
    else:
        info("No coin requests found.")


def _list_request_rows(rows) -> None:
    click.echo(f"{'ID':<20} {'Sender':<20} {'Amount':<15} {'Status':<12} {'Created':<20}")
    click.echo("-" * 87)
    for req in rows:
        amount_str = format_ait(req.get("amount")) if req.get("amount") is not None else "N/A"
        click.echo(
            f"{req.get('request_id', 'N/A'):<20} {req.get('sender', 'N/A'):<20} "
            f"{amount_str:<15} {req.get('status', 'N/A'):<12} {req.get('created_at') or 'N/A':<20}"
        )


def _list_from_hub(ctx, status, sender) -> None:
    params: dict = {}
    if status:
        params["status"] = status.lower()
    if sender:
        params["sender"] = sender
    data = _hub_ledger_get(ctx, "", params) or {}
    rows = data.get("requests", [])
    if not rows:
        _emit_no_requests(ctx)
        return
    _list_request_rows(rows)


def _list_from_ledger(ctx, status, sender) -> None:
    with get_db_session() as session:
        query = session.query(CoinRequest)

        if status:
            try:
                status_enum = CoinRequestStatus(status.lower())
                query = query.filter(CoinRequest.status == status_enum)
            except ValueError:
                abort(ctx, f"Invalid status: {status}")

        if sender:
            query = query.filter(CoinRequest.sender == sender)

        requests = query.order_by(CoinRequest.created_at.desc()).all()

        if not requests:
            _emit_no_requests(ctx)
            return

        click.echo(f"{'ID':<20} {'Sender':<20} {'Amount':<15} {'Status':<12} {'Created':<20}")
        click.echo("-" * 87)

        for req in requests:
            amount_str = format_ait(req.amount) if req.amount is not None else "N/A"
            status_str = req.status.value if req.status is not None else "N/A"
            created_str = req.created_at.strftime("%Y-%m-%d %H:%M:%S") if req.created_at is not None else "N/A"
            click.echo(f"{req.id:<20} {req.sender:<20} {amount_str:<15} {status_str:<12} {created_str:<20}")


@coin_requests.command(
    epilog="""Examples:

  aitbc coin-requests list

  aitbc coin-requests list --status pending --sender user-1"""
)
@click.option("--status", help="Filter by status (pending, approved, rejected, expired, failed)")
@click.option("--sender", help="Filter by sender")
@click.pass_context
def list(ctx, status, sender):
    """List coin transfer requests with optional status and sender filters."""
    if _reads_from_hub():
        # #4412: no local ledger is configured, so this host's sqlite would
        # be a stale private copy — the hub's ledger is the source of truth.
        _list_from_hub(ctx, status, sender)
        return
    _list_from_ledger(ctx, status, sender)


@coin_requests.command(
    epilog="""Examples:

  aitbc coin-requests approve --request-id req-123

  aitbc coin-requests approve --request-id req-123 --reason 'funded'"""
)
@click.option("--request-id", "request_id", required=True, help="The Request id.")
@click.option("--reason", help="Reason for approval")
@click.pass_context
def approve(ctx, request_id, reason):
    """Approve a pending coin transfer request by request ID."""
    if _reads_from_hub():
        # #4412: approving writes the ledger — on a non-ledger host that is
        # a private stale copy the hub never sees. Approval is a hub-side
        # operator step.
        abort(
            ctx,
            "This host holds no coin-request ledger — approval must run on the hub "
            "(or against a ledger copy selected with --db).",
        )
        return
    with get_db_session() as session:
        req = session.query(CoinRequest).filter(CoinRequest.id == request_id).first()

        if not req:
            abort(ctx, f"Request {request_id} not found.")
            return

        if req.status != CoinRequestStatus.PENDING:
            abort(ctx, f"Request {request_id} is not pending (status: {req.status.value if req.status else 'N/A'}).")
            return

        # expires_at bounds how long a request stays actionable (#1579): an
        # expired pending request can no longer be approved — the sweeper will
        # mark it EXPIRED on its next pass.
        if req.expires_at is not None and req.expires_at < datetime.now(UTC).replace(tzinfo=None):
            abort(ctx, f"Request {request_id} expired at {req.expires_at} — it can no longer be approved.")
            return

        req.status = CoinRequestStatus.APPROVED
        req.approved_by = "cli"
        req.approved_at = datetime.now(UTC).replace(tzinfo=None)
        req.rejection_reason = None
        audit_entry = f" | CLI approved at {datetime.now(UTC).isoformat()}"
        if reason:
            audit_entry += f" | Reason: {reason}"
        req.audit_log = (req.audit_log or "") + audit_entry

        click.echo(f"Request {request_id} approved successfully.")
        click.echo(f"Amount: {format_ait(req.amount) if req.amount is not None else 'N/A'} to {req.wallet_address}")

        # Send notification to sender
        notification_content = f"Coin request {req.id} APPROVED. Amount: {format_ait(req.amount) if req.amount is not None else 'N/A'} to {req.wallet_address}."
        send_agent_notification(req.sender if req.sender else "unknown", notification_content)


@coin_requests.command(
    epilog="""Examples:

  aitbc coin-requests reject --request-id req-123 --reason 'insufficient funds'

  aitbc coin-requests reject --request-id req-123 --reason 'invalid request'"""
)
@click.option("--request-id", "request_id", required=True, help="The Request id.")
@click.option("--reason", help="Reason for rejection", required=True)
@click.pass_context
def reject(ctx, request_id, reason):
    """Reject a pending coin transfer request with a required reason."""
    if _reads_from_hub():
        # #4412: same ledger-write guard as approve — a rejection recorded
        # only in a follower's private copy never reaches the hub.
        abort(
            ctx,
            "This host holds no coin-request ledger — rejection must run on the hub "
            "(or against a ledger copy selected with --db).",
        )
        return
    with get_db_session() as session:
        req = session.query(CoinRequest).filter(CoinRequest.id == request_id).first()

        if not req:
            abort(ctx, f"Request {request_id} not found.")
            return

        if req.status != CoinRequestStatus.PENDING:
            abort(ctx, f"Request {request_id} is not pending (status: {req.status.value if req.status else 'N/A'}).")
            return

        req.status = CoinRequestStatus.REJECTED
        req.approved_by = "cli"
        req.approved_at = datetime.now(UTC).replace(tzinfo=None)
        req.rejection_reason = reason
        audit_entry = f" | CLI rejected at {datetime.now(UTC).isoformat()} | Reason: {reason}"
        req.audit_log = (req.audit_log or "") + audit_entry

        click.echo(f"Request {request_id} rejected successfully.")

        # Send notification to sender
        notification_content = f"Coin request {req.id} REJECTED. Reason: {reason}."
        send_agent_notification(req.sender if req.sender else "unknown", notification_content)


def _load_executable_request(ctx, session, request_id):
    """Fetch the request and enforce the executable-state guards."""
    req = session.query(CoinRequest).filter(CoinRequest.id == request_id).first()

    if not req:
        abort(ctx, f"Request {request_id} not found.")
        return None

    if req.status != CoinRequestStatus.APPROVED:
        abort(ctx, f"Request {request_id} is not approved (status: {req.status.value if req.status else 'N/A'}).")
        return None

    # An approved grant past its expires_at is no longer spendable (#1579)
    # — same rule the hub's /execute endpoint enforces.
    if req.expires_at is not None and req.expires_at < datetime.now(UTC).replace(tzinfo=None):
        abort(ctx, f"Request {request_id} expired at {req.expires_at} — it can no longer be executed.")
        return None

    if req.transaction_hash:
        if str(req.transaction_hash).startswith(_EXECUTION_CLAIM_PREFIX):
            abort(
                ctx,
                f"Request {request_id} has an execution claim in flight ({req.transaction_hash}) — "
                "reconcile it (coin-requests reconcile/reopen, or the hub's execute path) before retrying.",
            )
        abort(ctx, f"Request {request_id} already executed (tx hash: {req.transaction_hash}).")
        return None
    return req


# Same marker the hub's /execute writes (#4390): `claiming:<iso>[:nonce=N]`.
# The hub's replay path (_recover_claimed_attempt) parses exactly this shape,
# so a CLI-held claim reconciles identically whichever side retries first.
_EXECUTION_CLAIM_PREFIX = "claiming:"


def _claim_local_execution(ctx, session, req, signed_tx) -> str:
    """#4390: CAS-claim the request before submit — the same guard the hub's
    /execute takes. Without it two concurrent executes (or a retry after an
    ambiguous submit) both pass the ``transaction_hash IS NULL`` read and
    both pay.

    The claim carries the attempt nonce and the signed envelope is persisted
    in the same write, so a crash between submit and record still leaves
    enough for reconcile. Commits immediately — the claim must be visible
    to a concurrent execute before this process submits anything.
    """
    nonce = signed_tx.get("nonce") if isinstance(signed_tx, dict) else None
    claim = f"{_EXECUTION_CLAIM_PREFIX}{datetime.now(UTC).isoformat()}"
    if nonce is not None:
        claim += f":nonce={nonce}"
    claimed = (
        session.query(CoinRequest)
        .filter(
            CoinRequest.id == req.id,
            CoinRequest.status == CoinRequestStatus.APPROVED,
            CoinRequest.transaction_hash.is_(None),
            (CoinRequest.expires_at.is_(None)) | (CoinRequest.expires_at > datetime.now(UTC).replace(tzinfo=None)),
        )
        .update(
            {"transaction_hash": claim, "signed_transaction": json.dumps(signed_tx)},
            synchronize_session=False,
        )
    )
    if not claimed:
        abort(ctx, f"Request {req.id} was claimed by a concurrent execution — reconcile before retrying.")
    session.commit()
    # Reload rather than assigning the marker locally: a dirty
    # ``req.transaction_hash = claim`` would flush on the NEXT commit and
    # silently resurrect the claim after _release_local_claim cleared it.
    session.refresh(req)
    return claim


def _release_local_claim(ctx, session, req, claim) -> None:
    """Release OUR claim after a definite refusal — CAS on the marker so a
    newer claim is never cleared. The row stays APPROVED and executable."""
    released = (
        session.query(CoinRequest)
        .filter(CoinRequest.id == req.id, CoinRequest.transaction_hash == claim)
        .update({"transaction_hash": None, "signed_transaction": None}, synchronize_session=False)
    )
    if released:
        session.commit()
        req.transaction_hash = None


def _hold_execution_claim(ctx, session, req, why: str) -> None:
    """Persist an audit note for a retained claim, then leave the row
    APPROVED + claimed — never silently re-executable (#4390)."""
    req.audit_log = (req.audit_log or "") + (
        f" | Execution claim {req.transaction_hash} held at {datetime.now(UTC).isoformat()} — {why}; reconcile before retry"
    )
    session.commit()


def _hub_faucet_api_key(ctx) -> str:
    """Resolve the API key for hub-forwarded execution; aborts when unset."""
    # FOLLOWER_API_KEY first: it is the one an island follower is meant to hold,
    # provisioned in the node's blockchain.env and scoped to /register and /execute.
    # The other two also open the agent WebSocket and coordinator-api's miner
    # endpoints, so they belong to hub operators only and are accepted here as a
    # fallback (V23-68).
    api_key = os.getenv("FOLLOWER_API_KEY") or os.getenv("COORDINATOR_API_KEY") or os.getenv("SECRET_KEY")
    if not api_key:
        abort(
            ctx,
            "No FAUCET_PRIVATE_KEY or GENESIS_PRIVATE_KEY locally and no API key set. "
            "Followers: FOLLOWER_API_KEY is provisioned by the hub operator "
            "in /etc/aitbc/blockchain.env. Do not use COORDINATOR_API_KEY on a follower.",
        )
        return ""
    return api_key


def _register_request_at_hub(ctx, base_url: str, api_key: str, req) -> None:
    """Register the request at the hub (idempotent) before executing it there."""
    import httpx

    # The hub pays from its own record of the request, not from what we send it,
    # so a request raised on this island has to exist there before it can execute.
    # Registering is idempotent, so re-running after a failure is safe.
    reg = httpx.post(
        f"{base_url}/register",
        json={
            "request_id": req.id,
            "sender": req.sender,
            "amount": req.amount,
            "wallet_address": req.wallet_address,
            "recipient": req.recipient,
        },
        headers={"x-api-key": api_key},
        timeout=30,
    )
    if reg.status_code != 200:
        abort(ctx, f"Hub registration failed: {reg.status_code} {reg.text}")
        return
    registered = reg.json()
    if registered.get("status") != "approved":
        abort(
            ctx,
            f"Hub has not approved {req.id}: {registered.get('reason', 'no reason given')}. "
            f"Status at hub: {registered.get('status')}. A hub operator must approve it.",
        )


def _execute_request_at_hub(ctx, req, execute_url: str, api_key: str) -> str:
    """POST the execute call to the hub; returns the tx hash."""
    import httpx

    resp = httpx.post(
        execute_url,
        json={
            "request_id": req.id,
            "sender": req.sender,
            "amount": req.amount,
            "wallet_address": req.wallet_address,
            "approved_by": req.approved_by or "cli",
        },
        headers={"x-api-key": api_key},
        timeout=30,
    )
    if resp.status_code == 200:
        tx_hash: str = resp.json().get("tx_hash")
        return tx_hash
    abort(ctx, f"Hub execution failed: {resp.status_code} {resp.text}")
    raise AssertionError("unreachable: abort always raises")


def _record_hub_execution(req, tx_hash: str) -> None:
    """Persist the hub-submitted hash and notify the sender."""
    req.transaction_hash = tx_hash
    audit_entry = f" | Forwarded to hub for execution at {datetime.now(UTC).isoformat()} | Hash: {tx_hash}"
    req.audit_log = (req.audit_log or "") + audit_entry
    click.echo(f"Transaction submitted by hub: {tx_hash}")
    click.echo(f"Amount: {format_ait(req.amount) if req.amount is not None else 'N/A'} to {req.wallet_address}")
    send_agent_notification(
        req.sender if req.sender else "unknown",
        f"Coin request {req.id} EXECUTED via hub. TX: {tx_hash}. Amount: {format_ait(req.amount) if req.amount is not None else 'N/A'}.",
    )


def _execute_via_hub(ctx, req) -> None:
    """Forward execution to the hub when no local genesis key exists."""
    from aitbc.config.hub import hub_agent_url

    hub_url = hub_agent_url()
    if not hub_url:
        abort(
            ctx,
            "No hub agent URL configured. Set HUB_AGENT_URL or HUB_DISCOVERY_URL in /etc/aitbc/blockchain.env.",
        )
        return
    api_key = _hub_faucet_api_key(ctx)
    base_url = f"{hub_url.rstrip('/')}/coin-requests"
    execute_url = f"{base_url}/execute"
    click.echo(f"No local genesis key — forwarding execution to hub: {execute_url}")
    try:
        _register_request_at_hub(ctx, base_url, api_key, req)
        tx_hash = _execute_request_at_hub(ctx, req, execute_url, api_key)
        _record_hub_execution(req, tx_hash)
    except CLIError:
        raise
    except _OPS_ERRORS as e:
        abort(ctx, f"Error forwarding to hub: {e}", from_exception=e)


def _sign_local_transfer(ctx, tx_service, req):
    """Check genesis config and balance, then build the signed transfer."""
    # Check genesis wallet configuration
    if not tx_service.genesis_address:
        abort(ctx, "FAUCET_ADDRESS or GENESIS_ADDRESS not configured")
        return None

    # Check balance before submission — a failed probe is not a zero
    # balance (#3092).
    try:
        balance = tx_service.get_balance(tx_service.genesis_address)
    except _OPS_ERRORS as e:
        abort(ctx, f"genesis balance probe failed: {e}")
        return None
    total_required = (req.amount or 0) + DEFAULT_TX_FEE_UNITS  # amount + fee
    if balance < total_required:
        abort(
            ctx,
            f"Insufficient balance. Required: {format_ait(total_required)}, Available: {format_ait(balance)}",
        )
        return None

    click.echo(f"Executing request {req.id}...")
    click.echo(f"Amount: {format_ait(req.amount) if req.amount is not None else 'N/A'} to {req.wallet_address}")
    click.echo(f"Genesis wallet balance: {format_ait(balance)}")

    if req.wallet_address is None or req.amount is None:
        abort(ctx, "Missing wallet_address or amount in request")
        return None
    signed_tx = tx_service.generate_signed_transaction(
        to_address=req.wallet_address, amount=req.amount, fee=DEFAULT_TX_FEE_UNITS
    )
    if not signed_tx:
        # Revert to PENDING for retry
        req.status = CoinRequestStatus.PENDING
        audit_entry = f" | Execution failed: could not generate signed transaction at {datetime.now(UTC).isoformat()}"
        req.audit_log = (req.audit_log or "") + audit_entry
        abort(ctx, "Failed to generate signed transaction")
        return None
    return signed_tx


def _submit_signed_tx(ctx, tx_service, req, signed_tx, session) -> None:
    """POST the signed transaction; reconcile-safe outcomes (#4390).

    Success records the tx hash. An ambiguous failure — a post-send timeout
    or 5xx the node may have accepted, or a 200 with no hash — KEEPS the
    claim and signed envelope for reconcile instead of reverting to an
    executable state (the old PENDING flip let a retry pay twice). Only a
    definite refusal — 4xx, or a failure proven pre-send — releases the
    claim so the request stays payable.
    """
    from ..utils.http_client import AITBCHTTPClient
    from aitbc.exceptions import AmbiguousRequestError

    http_client = AITBCHTTPClient(base_url=tx_service.rpc_url, timeout=30)
    try:
        result = http_client.post("/rpc/transaction", json=signed_tx)
    except AmbiguousRequestError as e:
        _hold_execution_claim(ctx, session, req, "submit outcome unknown — the node may have accepted it")
        abort(
            ctx,
            "Transaction submit outcome is unknown — the node may have accepted it. "
            "The execution claim is retained; reconcile before retrying.",
            from_exception=e,
        )
    except _OPS_ERRORS as e:
        _release_local_claim(ctx, session, req, req.transaction_hash)
        abort(ctx, f"Error submitting transaction: {e}", from_exception=e)

    tx_hash = result.get("transaction_hash")
    if not tx_hash:
        # A 200 without a hash is the same ambiguous class the hub treats as
        # a kept claim — the node may still have mempool-accepted the tx.
        _hold_execution_claim(ctx, session, req, "node returned no transaction hash")
        abort(ctx, "Transaction submission returned no hash — outcome unknown; claim retained for reconcile.")
        return

    # Update database with transaction hash
    req.transaction_hash = tx_hash
    req.signed_transaction = json.dumps(signed_tx)
    audit_entry = f" | Transaction executed at {datetime.now(UTC).isoformat()} | Hash: {tx_hash}"
    req.audit_log = (req.audit_log or "") + audit_entry

    click.echo(f"Transaction submitted successfully: {tx_hash}")
    click.echo(f"Amount: {format_ait(req.amount) if req.amount is not None else 'N/A'} to {req.wallet_address}")

    # Send notification to sender
    notification_content = f"Coin request {req.id} EXECUTED. Transaction hash: {tx_hash}. Amount: {format_ait(req.amount) if req.amount is not None else 'N/A'}."
    send_agent_notification(req.sender if req.sender else "unknown", notification_content)


@coin_requests.command(
    epilog="""Examples:

  aitbc coin-requests execute --request-id req-123"""
)
@click.option("--request-id", "request_id", required=True, help="The Request id.")
@click.option("--yes", "assume_yes", is_flag=True, help="Skip the execution confirmation prompt")
@click.pass_context
def execute(ctx, request_id, assume_yes):
    """Execute an approved coin transfer request by submitting a signed transaction."""
    with get_db_session() as session:
        req = _load_executable_request(ctx, session, request_id)
        if req is None:
            return

        # AUDIT-EDGE-CLI-COINREQ-EXECUTE-NOCONFIRM (#2884): executing moves
        # real funds (local genesis key or hub-forwarded) — gate it behind
        # the same confirm pattern transactions send --key-env uses.
        if not assume_yes:
            click.confirm(
                f"Execute coin request {req.id}: send "
                f"{format_ait(req.amount) if req.amount is not None else 'N/A'} AIT to {req.wallet_address or 'unknown'}?",
                abort=True,
            )

        # Initialize transaction service
        tx_service = TransactionService()

        # If no local genesis key, forward to hub for execution
        if not tx_service.genesis_private_key:
            _execute_via_hub(ctx, req)
            return

        signed_tx = _sign_local_transfer(ctx, tx_service, req)
        if signed_tx is None:
            return
        # #4390: claim (committed) before submit — a concurrent execute or a
        # retry after an ambiguous submit loses the CAS and never pays twice.
        _claim_local_execution(ctx, session, req, signed_tx)
        _submit_signed_tx(ctx, tx_service, req, signed_tx, session)


@coin_requests.command(
    epilog="""Examples:

  aitbc coin-requests show --request-id req-123"""
)
@click.option("--request-id", "request_id", required=True, help="The Request id.")
@click.pass_context
def show(ctx, request_id):
    """Show details of a specific coin transfer request."""
    if _reads_from_hub():
        # #4412: ask the hub — a follower's local copy can be stale or absent.
        data = _hub_ledger_get(ctx, request_id)
        if data is None:
            abort(ctx, f"Request {request_id} not found.")
            return
        click.echo(f"Request ID: {data.get('request_id')}")
        click.echo(f"Sender: {data.get('sender')}")
        click.echo(f"Recipient: {data.get('recipient')}")
        amount = data.get("amount")
        click.echo(f"Amount: {format_ait(amount) if amount is not None else 'N/A'}")
        click.echo(f"Wallet Address: {data.get('wallet_address')}")
        click.echo(f"Status: {data.get('status')}")
        click.echo(f"Approval Mode: {data.get('approval_mode')}")
        click.echo(f"Approved By: {data.get('approved_by')}")
        click.echo(f"Approved At: {data.get('approved_at')}")
        click.echo(f"Rejection Reason: {data.get('rejection_reason')}")
        click.echo(f"Created At: {data.get('created_at')}")
        click.echo(f"Expires At: {data.get('expires_at')}")
        click.echo(f"Transaction Hash: {data.get('transaction_hash')}")
        click.echo(f"Audit Log: {data.get('audit_log')}")
        return

    with get_db_session() as session:
        req = session.query(CoinRequest).filter(CoinRequest.id == request_id).first()

        if not req:
            abort(ctx, f"Request {request_id} not found.")
            return

        click.echo(f"Request ID: {req.id}")
        click.echo(f"Sender: {req.sender}")
        click.echo(f"Recipient: {req.recipient}")
        click.echo(f"Amount: {format_ait(req.amount) if req.amount is not None else 'N/A'}")
        click.echo(f"Wallet Address: {req.wallet_address}")
        click.echo(f"Status: {req.status.value}")  # type: ignore[union-attr]
        click.echo(f"Approval Mode: {req.approval_mode}")
        click.echo(f"Approved By: {req.approved_by}")
        click.echo(f"Approved At: {req.approved_at}")
        click.echo(f"Rejection Reason: {req.rejection_reason}")
        click.echo(f"Created At: {req.created_at}")
        click.echo(f"Expires At: {req.expires_at}")
        click.echo(f"Transaction Hash: {req.transaction_hash}")
        click.echo(f"Audit Log: {req.audit_log}")


def _chain_tx_is_sealed(rpc_url: str, tx_hash: str, chain_id: str | None = None) -> bool | None:
    """Is this hash *settled* on chain? None when that cannot be determined.

    A 200 from ``/rpc/transaction/{hash}`` only proves the node knows the
    hash — a rejected or still-pending payout returns 200 too, and counting
    it as paid is what let `reopen` refuse to undo a payment that never
    happened (#2518). Settled means ``status == "confirmed"`` with a
    ``block_height``; a terminal non-confirmed status (``failed`` /
    ``rejected``) is absent for payment purposes, and a mempool ``pending``
    view is unverifiable — it may still seal.

    The tri-state matters: a missing or dead transaction is a discrepancy to
    act on, an unreachable node or pending tx is not, and treating either as
    "paid" would invite someone to reopen a request that was paid perfectly
    well — or as "absent" would pay twice.

    `chain_id` is left off unless asked for. The node knows which chain it is serving and
    the caller does not: guessing here — from `CHAIN_ID`, which defaults to `ait-hub` while
    the hub actually serves `ait-localnet` — sends a chain nobody has, and every
    hash comes back 404. That failure reads as "no payout was ever made", which is exactly
    the state that invites reopening requests that were paid. Pass `--chain-id` to query a
    node serving several islands.
    """
    url = f"{rpc_url.rstrip('/')}/rpc/transaction/{tx_hash}"
    try:
        response = requests.get(url, params={"chain_id": chain_id} if chain_id else None, timeout=10)
    except requests.RequestException as e:
        click.echo(f"  Could not reach {rpc_url}: {e}")
        return None
    if response.status_code == 404:
        return False
    if response.status_code != 200:
        click.echo(f"  Unexpected {response.status_code} from {rpc_url}: {response.text[:200]}")
        return None
    try:
        body = response.json()
    except ValueError:
        click.echo(f"  Unparseable response from {rpc_url}")
        return None
    if not isinstance(body, dict):
        return None
    status = body.get("status")
    if status in ("failed", "rejected"):
        return False
    if status == "confirmed" and body.get("block_height") is not None:
        return True
    return None


def _reconcile_verdict(rpc_url, chain_id, req_id, tx_hash) -> str:
    """Classify one executed row's tx on chain: ``stranded`` (live
    ``claiming:`` marker), ``unreachable`` (node could not answer),
    ``settled`` or ``missing``."""
    if tx_hash.startswith("claiming:"):
        click.echo(f"{req_id}: stranded mid-execution ({tx_hash}) — reconcile against the chain by hand")
        return "stranded"
    settled = _chain_tx_is_sealed(rpc_url, tx_hash, chain_id)
    if settled is None:
        return "unreachable"
    if settled:
        return "settled"
    return "missing"


def _reconcile_counts(req_id, tx_hash, amount, wallet_address, verdict) -> tuple[int, int, int]:
    """Map a verdict to (checked, missing, unreachable) deltas and print the
    row detail for a ``missing`` settlement."""
    if verdict == "stranded":
        return 0, 0, 0
    if verdict == "unreachable":
        return 1, 0, 1
    if verdict == "settled":
        return 1, 0, 0
    amount_str = format_ait(amount) if amount is not None else "N/A"
    click.echo(f"{req_id}: no settled {tx_hash} on chain")
    click.echo(f"  claims {amount_str} paid to {wallet_address}")
    return 1, 1, 0


def _reconcile_hub(ctx, rpc_url, chain_id) -> None:
    # #4412: sweep the hub's ledger — this host's copy would check the
    # wrong (or no) rows. --annotate writes audit_log, which only the
    # ledger holder can do, so it stays a local-ledger option.
    data = _hub_ledger_get(ctx, "", {"executed_only": "true", "limit": "10000"}) or {}
    hub_rows = [
        (r.get("request_id"), r.get("transaction_hash"), r.get("amount"), r.get("wallet_address"))
        for r in data.get("requests", [])
        if r.get("transaction_hash")
    ]
    checked = missing = unreachable = 0
    for req_id, tx_hash, amount, wallet_address in hub_rows:
        c, m, u = _reconcile_counts(
            req_id, str(tx_hash), amount, wallet_address, _reconcile_verdict(rpc_url, chain_id, req_id, str(tx_hash))
        )
        checked += c
        missing += m
        unreachable += u
    click.echo(f"\n{checked} checked, {missing} not on chain, {unreachable} unverifiable")
    if missing:
        click.echo("Re-run on the hub with --annotate to record these, or `reopen <id>` to make one executable again.")


def _reconcile_local(rpc_url, annotate, chain_id) -> None:
    checked = missing = unreachable = 0
    with get_db_session() as session:
        executed = session.query(CoinRequest).filter(CoinRequest.transaction_hash.isnot(None)).all()
        for req in executed:
            tx_hash = str(req.transaction_hash)
            c, m, u = _reconcile_counts(
                req.id, tx_hash, req.amount, req.wallet_address, _reconcile_verdict(rpc_url, chain_id, req.id, tx_hash)
            )
            checked += c
            missing += m
            unreachable += u
            if m and annotate:
                entry = f" | Reconciled {datetime.now(UTC).isoformat()}: {tx_hash} not settled on chain at {rpc_url}"
                req.audit_log = (req.audit_log or "") + entry
                click.echo("  recorded in audit log")

    click.echo(f"\n{checked} checked, {missing} not on chain, {unreachable} unverifiable")
    if missing and not annotate:
        click.echo("Re-run with --annotate to record these, or `reopen <id>` to make one executable again.")


@coin_requests.command(
    epilog="""Examples:

  aitbc coin-requests reconcile

  aitbc coin-requests reconcile --annotate --chain-id ait-mainnet"""
)
@click.option("--rpc-url", default=None, help="Blockchain RPC to check against (defaults to BLOCKCHAIN_RPC_URL)")
@click.option("--annotate", is_flag=True, help="Record the discrepancy in each affected request's audit log")
@click.option("--chain-id", default=None, help="Island to query; omit to let the node answer for its own chain")
@click.pass_context
def reconcile(ctx, rpc_url, annotate, chain_id):
    """Check executed coin requests against the chain and report or annotate discrepancies."""
    if _reads_from_hub():
        if annotate:
            abort(
                ctx,
                "--annotate writes the ledger's audit log, which only the hub can do. "
                "Run `aitbc coin-requests reconcile --annotate` on the hub, or pass --db "
                "to select a local ledger copy.",
            )
            return
    if not rpc_url:
        from ..config import get_config

        rpc_url = get_config().blockchain_rpc_url
    click.echo(f"Checking executed coin requests against {rpc_url}\n")
    if _reads_from_hub():
        _reconcile_hub(ctx, rpc_url, chain_id)
    else:
        _reconcile_local(rpc_url, annotate, chain_id)


def _claim_marker_verdict(req, claim: str, rpc_url: str) -> tuple[str, str | None]:
    """Classify a ``claiming:`` marker for ``reopen`` (#4389).

    Runs the same chain/mempool scan the service's claim recovery uses
    (``aitbc.coin_request_claims``) so reopen cannot re-arm a request
    whose signed attempt already reached the chain. Returns
    ``(verdict, found_hash)`` where verdict is ``"paid"`` (the attempt's
    tx was found on chain), ``"unknown"`` (the scan could not prove
    absence — unreachable node, unhashable match, no faucet sender),
    ``"live"`` (nothing found yet but the claim may still belong to an
    in-flight attempt) or ``"clear"`` (stale claim, nothing on chain).
    """
    nonce = _coin_claims.claim_nonce(claim)
    age = _coin_claims.claim_age_seconds(claim)
    live = age is None or age < _coin_claims.EXECUTION_CLAIM_LIVE_SECONDS
    if nonce is None:
        # A bare claim was written before signing finished — nothing was
        # ever submitted, but a LIVE one may belong to a signer mid-flight.
        return ("live" if live else "clear", None)
    found = _coin_claims.scan_claimed_attempt_on_chain(
        str(req.id),
        nonce,
        int(req.amount or 0),
        str(req.wallet_address or ""),
        rpc_url=rpc_url,
    )
    if found == "keep":
        return "unknown", None
    if found:
        return "paid", found
    return ("live" if live else "clear"), None


def _reopen_claim_marker(ctx, req, claim: str, rpc_url: str, force: bool) -> str:
    """Reopen path for a ``claiming:`` marker (#4389): refuse unless the
    chain proves the claimed attempt never landed (or ``--force``), and
    return the audit-log detail describing what actually happened."""
    verdict, found_hash = _claim_marker_verdict(req, claim, rpc_url)
    if verdict == "paid" and not force:
        abort(
            ctx,
            f"Refusing to reopen: the claimed attempt {found_hash} is on chain at {rpc_url}. "
            "This request may already be paid — reconcile it instead of reopening.",
        )
    if verdict == "unknown" and not force:
        abort(ctx, "Refusing to reopen: could not confirm with the chain whether the claimed attempt landed.")
    if verdict == "live" and not force:
        abort(
            ctx,
            "Refusing to reopen: the claim marker is still live — an execute attempt may be "
            "in flight. Retry once it ages out, or pass --force if you have reconciled by hand.",
        )
    if verdict == "paid":
        click.echo(f"Refusing to reopen: claimed attempt {found_hash} is on chain.")
        click.echo("--force given; reopening a request whose claimed attempt reached the chain.")
        return f"cleared claim marker {claim} despite on-chain attempt {found_hash} (--force)"
    if verdict == "unknown":
        click.echo("--force given; reopening a claim marker the chain could not verify.")
        return f"cleared claim marker {claim} despite unverifiable chain state (--force)"
    if verdict == "live":
        click.echo("--force given; reopening a still-live claim marker.")
        return f"cleared live claim marker {claim} (--force)"
    return f"cleared stale claim marker {claim} (no matching payout on chain at {rpc_url})"


@coin_requests.command(
    epilog="""Examples:

  aitbc coin-requests reopen --request-id req-123

  aitbc coin-requests reopen --request-id req-123 --force"""
)
@click.option("--request-id", "request_id", required=True, help="The Request id.")
@click.option("--rpc-url", default=None, help="Blockchain RPC to check against (defaults to BLOCKCHAIN_RPC_URL)")
@click.option("--force", is_flag=True, help="Reopen even though the chain still has the transaction")
@click.option("--chain-id", default=None, help="Island to query; omit to let the node answer for its own chain")
@click.pass_context
def reopen(ctx, request_id, rpc_url, force, chain_id):
    """Clear a request's transaction hash so it can be executed again."""
    if not rpc_url:
        from ..config import get_config

        rpc_url = get_config().blockchain_rpc_url
    with get_db_session() as session:
        req = session.query(CoinRequest).filter(CoinRequest.id == request_id).first()
        if not req:
            abort(ctx, f"Request {request_id} not found.")
            return
        if not req.transaction_hash:
            abort(ctx, f"Request {request_id} has no transaction hash — it is already executable.")
            return

        tx_hash = str(req.transaction_hash)
        if tx_hash.startswith(_coin_claims.EXECUTION_CLAIM_PREFIX):
            # #4389: a claim marker is not a hash — the hub may have signed
            # and submitted a payout that never got its hash recorded.
            # Re-arming on the marker alone can pay twice, so run the same
            # chain/mempool scan the service's claim recovery uses.
            audit_detail = _reopen_claim_marker(ctx, req, tx_hash, rpc_url, force)
        else:
            settled = _chain_tx_is_sealed(rpc_url, tx_hash, chain_id)
            if settled is None and not force:
                abort(ctx, "Refusing to reopen: could not confirm with the chain whether this was paid.")
                return
            if settled:
                if not force:
                    abort(ctx, f"Refusing to reopen: {tx_hash} is settled on chain. This request was paid.")
                    return
                click.echo(f"Refusing to reopen: {tx_hash} is settled on chain. This request was paid.")
                click.echo("--force given; reopening a request the chain says was paid.")
            audit_detail = f"cleared {tx_hash} (not settled on chain at {rpc_url})"

        entry = f" | Reopened {datetime.now(UTC).isoformat()}: {audit_detail}"
        req.audit_log = (req.audit_log or "") + entry
        req.transaction_hash = None
        click.echo(f"Reopened {request_id}. It is executable again — the hub will pay it if you execute it.")


def _read_wallet_address(ctx: click.Context, wallet: str) -> str:
    """Resolve a wallet name to its address from local wallet files.

    Aborts (non-zero exit) when the wallet is missing or unreadable — the
    caller is a write path that cannot proceed without an address.
    """
    from aitbc_cli.utils.wallet_paths import find_wallet_file

    wallet_path = find_wallet_file(wallet)
    if wallet_path is None or not Path(wallet_path).exists():
        abort(ctx, f"wallet '{wallet}' not found in the configured wallet directories.")
    wallet_path = cast(Path, wallet_path)

    try:
        wallet_data = json.loads(Path(wallet_path).read_text())
    except _OPS_ERRORS as e:
        abort(ctx, f"Error reading wallet file: {e}", from_exception=e)
        raise AssertionError("unreachable") from e

    wallet_address: str | None = wallet_data.get("address")
    if not wallet_address:
        abort(ctx, "wallet file has no 'address' field.")
    return cast(str, wallet_address)


def _hub_post(ctx: click.Context, url: str, payload: dict, headers: dict, action: str):
    """POST to the hub coin-requests API; aborts on transport errors."""
    try:
        return requests.post(url, json=payload, headers=headers, timeout=30)
    except _OPS_ERRORS as e:
        abort(ctx, f"Error {action}: {e}", from_exception=e)


def _signed_hub_post(
    ctx: click.Context, url: str, path: str, payload: dict, headers: dict, action: str, signing: tuple[str, str] | None
):
    """POST with the agent-proof signature covering the exact wire bytes.

    #5253: automatic approval requires the caller to prove key-holding of the
    receiving wallet. The signature is over the exact serialized body, so the
    payload is serialized once here and those very bytes go on the wire —
    ``requests``' own ``json=`` serialization would risk a byte-level
    mismatch the verifier correctly rejects.
    """
    body = json.dumps(payload).encode()
    final_headers = dict(headers)
    if signing is not None:
        agent_id, private_key = signing
        final_headers.update(signed_request_headers(agent_id, private_key, method="POST", path=path, body=body))
    try:
        return requests.post(url, data=body, headers=final_headers, timeout=30)
    except _OPS_ERRORS as e:
        abort(ctx, f"Error {action}: {e}", from_exception=e)


def _record_local_request(
    request_id: str,
    sender: str,
    recipient: str,
    amount_units: int,
    wallet_address: str,
    status: str | None,
    reason: str,
    now: datetime,
    expires_at: datetime | None = None,
) -> None:
    """Keep a local record so the follower can track/execute/reopen it later."""
    with get_db_session() as session:
        existing = session.query(CoinRequest).filter(CoinRequest.id == request_id).first()
        if existing is None:
            status_enum = (
                CoinRequestStatus(status) if status in {s.value for s in CoinRequestStatus} else CoinRequestStatus.PENDING
            )
            session.add(
                CoinRequest(
                    id=request_id,
                    sender=sender,
                    recipient=recipient,
                    amount=amount_units,
                    wallet_address=wallet_address,
                    status=status_enum,
                    approval_mode="automatic" if status == "approved" else "manual",
                    approved_by="coin-request-policy" if status == "approved" else None,
                    approved_at=now if status == "approved" else None,
                    created_at=now,
                    # #5253: the copy carries the hub's own deadline — an
                    # automatic approval lapses after one hour there, and a
                    # local row showing 24h would display an open approval
                    # the hub has long since stopped honoring.
                    expires_at=expires_at or (now + timedelta(hours=24)),
                    audit_log=f"Registered by CLI at {now.isoformat()} | {status}: {reason}",
                )
            )


def _register_with_hub(
    ctx: click.Context,
    base_url: str,
    headers: dict,
    request_id: str,
    sender: str,
    recipient: str,
    amount_units: int,
    wallet_address: str,
    now: datetime,
    signing: tuple[str, str] | None = None,
) -> bool:
    """Register the request with the hub and record it locally.

    Returns True only when the hub auto-approved the request — the caller
    should then execute it immediately.
    """
    reg = _signed_hub_post(
        ctx,
        f"{base_url}/register",
        "/api/v1/agent/coin-requests/register",
        {
            "request_id": request_id,
            "sender": sender,
            "amount": amount_units,
            "wallet_address": wallet_address,
            "recipient": recipient,
        },
        headers,
        "registering request",
        signing,
    )

    if reg.status_code != 200:
        abort(ctx, f"Hub registration failed: {reg.status_code} {reg.text}")

    reg_data = reg.json()
    status = reg_data.get("status")
    reason = reg_data.get("reason", "no reason given")

    hub_expires = None
    raw_expires = reg_data.get("expires_at")
    if raw_expires:
        try:
            hub_expires = datetime.fromisoformat(raw_expires).replace(tzinfo=None)
        except ValueError:
            hub_expires = None
    _record_local_request(
        request_id, sender, recipient, amount_units, wallet_address, status, reason, now, expires_at=hub_expires
    )

    if status != "approved":
        click.echo(f"Request {request_id} registered with status '{status}'.")
        click.echo(f"  reason: {reason}")
        click.echo("It can be approved and executed by a hub operator with:")
        click.echo(f"  aitbc coin-requests approve {request_id}")
        click.echo(f"  aitbc coin-requests execute {request_id}")
        return False
    return True


def _execute_approved_request(
    ctx: click.Context,
    base_url: str,
    headers: dict,
    request_id: str,
    sender: str,
    amount_units: int,
    wallet_address: str,
    signing: tuple[str, str] | None = None,
) -> None:
    """Auto-execute a request the hub has already approved."""
    resp = _signed_hub_post(
        ctx,
        f"{base_url}/execute",
        "/api/v1/agent/coin-requests/execute",
        {
            "request_id": request_id,
            "sender": sender,
            "amount": amount_units,
            "wallet_address": wallet_address,
            "approved_by": "cli",
        },
        headers,
        "executing request",
        signing,
    )

    if resp.status_code != 200:
        abort(ctx, f"Hub execution failed: {resp.status_code} {resp.text}")
        return

    result = resp.json()
    tx_hash = result.get("tx_hash")
    click.echo(f"Request {request_id} executed.")
    click.echo(f"  transaction: {tx_hash}")
    click.echo(f"  amount: {format_ait(amount_units)} to {wallet_address}")


@coin_requests.command(
    name="request",
    epilog="""Examples:

  aitbc coin-requests request

  aitbc coin-requests request --wallet default --amount 3""",
)
@click.option("--wallet", default="default", show_default=True, help="Wallet name to receive the coins.")
@click.option("--amount", type=int, default=3, show_default=True, help="Amount in AIT.")
@click.option("--sender", default=None, help="Sender id (defaults to hostname-wallet-suffix).")
@click.option("--recipient", default="hub-coordinator", show_default=True, help="Recipient agent id.")
@click.option("--request-id", default=None, help="Request id (defaults to a unique value).")
@click.option("--yes", "assume_yes", is_flag=True, help="Skip the auto-execute confirmation prompt")
@wallet_password_options
@click.pass_context
def request_coins(ctx, wallet, amount, sender, recipient, request_id, assume_yes, password, password_file, password_stdin):
    """Request a one-time initial coin grant from the hub for a local wallet.

    This is the follower-side entry point: it registers the request with the hub,
    and, if the hub's coin-request policy auto-approves it, executes it immediately.
    """
    if amount <= 0:
        abort(ctx, "amount must be positive.")

    wallet_address = _read_wallet_address(ctx, wallet)

    if not sender:
        suffix = wallet_address[-8:] if len(wallet_address) >= 8 else wallet_address
        sender = f"{socket.gethostname()}-{suffix}"

    if not request_id:
        request_id = f"req-{sender}-{int(time.time())}"

    amount_units = ait_to_units(amount)
    now = datetime.now(UTC).replace(tzinfo=None)

    try:
        hub = _agent_api_base()
    except RuntimeError as e:
        abort(ctx, str(e), from_exception=e)

    api_key = os.getenv("FOLLOWER_API_KEY") or os.getenv("COORDINATOR_API_KEY") or os.getenv("SECRET_KEY")
    if not api_key:
        abort(ctx, "no API key available. Set FOLLOWER_API_KEY for followers.")

    # #5253: automatic approval requires proof the caller holds the receiving
    # wallet — the request signs with the wallet's own key. The sender must be
    # the agent name that key is registered under at the hub; a wrong name
    # answers 422 (authenticated requests must name their own agent id).
    _, signing_key, _ = load_wallet_for_payment(
        ctx,
        wallet_name=wallet,
        password=password,
        password_file=password_file,
        password_stdin=password_stdin,
        require_private_key=True,
    )
    if signing_key is None:
        # unreachable in practice — require_private_key=True aborts inside the
        # loader — but the type narrows here, not by assertion.
        abort(ctx, f"wallet '{wallet}' has no usable private key for signing")
    signing = (sender, cast(str, signing_key))

    base_url = f"{hub.rstrip('/')}/coin-requests"
    headers = {"x-api-key": api_key, "Content-Type": "application/json"}

    click.echo(f"Requesting {format_ait(amount_units)} to {wallet_address} as {sender}")

    # Register with the hub. A registered-but-not-approved request is a clean
    # outcome (exit 0): the request now waits on a hub operator.
    if not _register_with_hub(
        ctx, base_url, headers, request_id, sender, recipient, amount_units, wallet_address, now, signing=signing
    ):
        return

    # Auto-execute the approved request — real funds move, so confirm first
    # unless --yes (AUDIT-EDGE-CLI-COINREQ-EXECUTE-NOCONFIRM #2884).
    if not assume_yes:
        click.confirm(
            f"Hub approved {request_id}: send {format_ait(amount_units)} AIT to {wallet_address}?",
            abort=True,
        )
    _execute_approved_request(ctx, base_url, headers, request_id, sender, amount_units, wallet_address, signing=signing)
