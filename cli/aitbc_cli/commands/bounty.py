"""Bounty commands for the V23-42 agent-economy surface.

Calls the operator-signed ``/rpc/bounty/*`` routes: deploy locks the reward
(BOUNTY_LOCK), submit records a solution, verify pays the winner
(BOUNTY_PAYOUT), dispute marks the contract disputed, and expire refunds the
remaining amount to the creator (BOUNTY_REFUND). Every write body is signed
by the operator wallet — canonical JSON → keccak256 → secp256k1 — and the
signed ``bounty_id`` must match the path id where the route binds it.
"""

from __future__ import annotations

import uuid
from decimal import Decimal
from typing import Any

import click
import httpx

from aitbc.exceptions import AITBCError
from ..utils import DECIMAL, output, resolve_output_format
from ..utils.error_handling import CLIError, abort
from ..utils.http_client import AITBCHTTPClient
from ..utils.signed_rpc import amount_to_units, operator_options, post_signed, post_signed_resolved, resolve_rpc_url
from ..utils.tx_history import pending_protocol_matches, pending_tx_type, scan_transactions_for_payload_id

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

  aitbc bounty deploy --bounty-id bounty-1 --amount 50 --wallet-name operator

  aitbc bounty submit --bounty-id bounty-1 --submission-id sub-1 --wallet-name operator"""
)
def bounty():
    """Manage bounty locks and submissions (operator-signed /rpc/bounty routes)."""
    pass


@bounty.command(
    epilog="""Examples:

  aitbc bounty deploy --bounty-id bounty-1 --amount 50

  aitbc bounty deploy --amount 25 --memo 'summarise the whitepaper'"""
)
@click.option("--bounty-id", "bounty_id", default=None, help="Bounty identifier (generated when omitted)")
@click.option("--amount", "amount", required=True, type=DECIMAL, help="Reward amount to lock, in AIT")
@click.option(
    "--user-address",
    "user_address",
    default=None,
    help="Creator address funding the lock (defaults to the signing wallet)",
)
@click.option("--memo", "memo", default=None, help="Optional description carried in the signed body")
@click.option(
    "--deadline-height",
    "deadline_height",
    default=None,
    type=int,
    help="Earliest block height at which the bounty may be expired (omit to allow expiry at any height)",
)
@operator_options
@click.pass_context
def deploy(ctx, bounty_id, amount: Decimal, user_address, memo, deadline_height, **kw):
    """Deploy a bounty lock (queues a BOUNTY_LOCK protocol transfer)."""
    fields = {
        "bounty_id": bounty_id or f"bounty-{uuid.uuid4().hex[:16]}",
        "user_address": user_address,
        "reward_amount": amount_to_units(amount),
        "memo": memo,
        "deadline_height": deadline_height,
    }
    post_signed(ctx, "/rpc/bounty/deploy", fields, default_user_field="user_address", title="Bounty Deploy", **kw)


@bounty.command(
    epilog="""Example:

  aitbc bounty submit --bounty-id bounty-1 --submission-id sub-1 --memo 'ipfs://solution'"""
)
@click.option("--bounty-id", "bounty_id", required=True, help="Bounty identifier to submit against")
@click.option("--submission-id", "submission_id", default=None, help="Submission identifier (generated when omitted)")
@click.option(
    "--user-address",
    "user_address",
    default=None,
    help="Submitter address (defaults to the signing wallet)",
)
@click.option("--memo", "memo", default=None, help="Solution reference/note carried in the signed body")
@operator_options
@click.pass_context
def submit(ctx, bounty_id, submission_id, user_address, memo, **kw):
    """Submit a solution for a bounty (submission record)."""
    fields = {
        "bounty_id": bounty_id,
        "submission_id": submission_id or f"submission-{uuid.uuid4().hex[:16]}",
        "user_address": user_address,
        "memo": memo,
    }
    post_signed(
        ctx,
        f"/rpc/bounty/{bounty_id}/submit",
        fields,
        default_user_field="user_address",
        title="Bounty Submission",
        **kw,
    )


@bounty.command(
    epilog="""Examples:

  aitbc bounty verify --bounty-id bounty-1 --submission-id sub-1

  aitbc bounty verify --bounty-id bounty-1 --submission-id sub-1 --reject"""
)
@click.option("--bounty-id", "bounty_id", required=True, help="Bounty identifier")
@click.option("--submission-id", "submission_id", required=True, help="Submission identifier under review")
@click.option(
    "--reject/--approve",
    "reject",
    default=False,
    help="Reject the submission instead of paying it out (default: approve)",
)
@operator_options
@click.pass_context
def verify(ctx, bounty_id, submission_id, reject, **kw):
    """Verify a bounty submission — approval queues the BOUNTY_PAYOUT."""
    fields = {"bounty_id": bounty_id, "submission_id": submission_id, "verified": not reject}
    post_signed_resolved(ctx, f"/rpc/bounty/{bounty_id}/verify", fields, title="Bounty Verify", **kw)


@bounty.command(
    epilog="""Example:

  aitbc bounty dispute --bounty-id bounty-1 --submission-id sub-1 --reason 'plagiarised'"""
)
@click.option("--bounty-id", "bounty_id", required=True, help="Bounty identifier to dispute")
@click.option("--submission-id", "submission_id", default=None, help="Submission to mark disputed")
@click.option("--reason", "reason", default=None, help="Dispute reason carried in the signed body")
@operator_options
@click.pass_context
def dispute(ctx, bounty_id, submission_id, reason, **kw):
    """Mark a bounty (and optionally one submission) disputed."""
    fields = {"bounty_id": bounty_id, "submission_id": submission_id, "reason": reason}
    post_signed(ctx, f"/rpc/bounty/{bounty_id}/dispute", fields, title="Bounty Dispute", **kw)


@bounty.command(
    epilog="""Examples:

  aitbc bounty resolve --bounty-id bounty-1 --pay --submission-id sub-1 --wallet-name operator
  aitbc bounty resolve --bounty-id bounty-1 --refund --wallet-name operator"""
)
@click.option("--bounty-id", "bounty_id", required=True, help="Disputed bounty identifier")
@click.option("--pay", "resolution", flag_value="pay", help="Uphold the submission: pay the remaining lock to the submitter")
@click.option("--refund", "resolution", flag_value="refund", help="Side with the creator: refund the remaining lock")
@click.option("--submission-id", "submission_id", default=None, help="Submission being upheld (required for --pay)")
@operator_options
@click.pass_context
def resolve(ctx, bounty_id, resolution, submission_id, **kw):
    """Resolve a disputed bounty (#5050): pay the submitter or refund the creator.

    A dispute freezes the bounty — verify cannot pay and expire cannot refund
    until the operator rules. The resolution signs and binds the payout values
    through the same two-phase resolve_only exchange as expire.
    """
    if resolution is None:
        raise click.UsageError("exactly one of --pay or --refund is required")
    if resolution == "pay" and not submission_id:
        raise click.UsageError("--pay requires --submission-id")
    fields: dict[str, object] = {"bounty_id": bounty_id, "resolution": resolution}
    if submission_id:
        fields["submission_id"] = submission_id
    post_signed_resolved(
        ctx,
        f"/rpc/bounty/{bounty_id}/resolve",
        fields,
        title="Bounty Resolve",
        **kw,
    )


@bounty.command(
    epilog="""Example:

  aitbc bounty expire --bounty-id bounty-1 --wallet-name operator"""
)
@click.option("--bounty-id", "bounty_id", required=True, help="Bounty identifier to expire")
@click.option(
    "--user-address",
    "user_address",
    default=None,
    help="Creator address the refund pays (defaults to the signing wallet)",
)
@operator_options
@click.pass_context
def expire(ctx, bounty_id, user_address, **kw):
    """Expire a bounty and refund the remaining lock to its creator."""
    fields = {"bounty_id": bounty_id, "user_address": user_address}
    post_signed_resolved(
        ctx,
        f"/rpc/bounty/{bounty_id}/expire",
        fields,
        default_user_field="user_address",
        title="Bounty Expire",
        **kw,
    )


@bounty.command(
    epilog="""Examples:

  aitbc bounty status --bounty-id bounty-1

  aitbc bounty status --bounty-id bounty-1 --rpc-url http://node2.example.net:8202 --json"""
)
@click.option("--bounty-id", "bounty_id", required=True, help="Bounty identifier to look up on-chain")
@click.option("--chain-id", "chain_id", default=None, help="Chain ID to query (defaults to the node's)")
@click.option("--rpc-url", "rpc_url", default=None, help="Blockchain RPC URL (overrides config)")
@click.option("--limit", "limit", default=5000, type=int, help="Max transactions scanned per type")
@click.option("--json", "as_json", is_flag=True, help="Emit the result as JSON")
@click.pass_context
def status(ctx, bounty_id, chain_id, rpc_url, limit, as_json):
    """Show the on-chain lock/payout/refund transfers recorded for a bounty."""
    rpc = resolve_rpc_url(ctx, rpc_url)
    client = AITBCHTTPClient(base_url=rpc, timeout=15)
    found: dict[str, Any] = {}
    truncated = False
    for tx_type in ("BOUNTY_LOCK", "BOUNTY_PAYOUT", "BOUNTY_REFUND"):
        try:
            # #2507: page with before_id until the id's rows are found or the
            # scan budget/history ends — a single newest-N window read
            # found:false for ids older than the window.
            matches, hit_cap = scan_transactions_for_payload_id(
                client,
                transaction_type=tx_type,
                payload_key="bounty_id",
                payload_id=bounty_id,
                chain_id=chain_id,
                limit=limit,
            )
        except _OPS_ERRORS as e:
            abort(ctx, f"/rpc/transactions lookup failed: {e}", from_exception=e)
        truncated = truncated or hit_cap
        if matches:
            found[tx_type] = matches
    # The BOUNTY_LOCK payload carries the deploy-time deadline_height when the
    # bounty was deployed with one (#2368); surface it at the top level.
    deadline_height = None
    for tx in found.get("BOUNTY_LOCK", []):
        deadline_height = (tx.get("payload") or {}).get("deadline_height")
        if deadline_height is not None:
            break
    # #2457: a queued-but-unsealed BOUNTY_* transfer is invisible to the
    # sealed scan above — surface it from the mempool so `state` can say
    # pending|sealed instead of reading as absent until the next block.
    pending: dict[str, list[dict[str, Any]]] = {}
    pending_error = False
    try:
        for row in pending_protocol_matches(
            client,
            tx_types=("BOUNTY_LOCK", "BOUNTY_PAYOUT", "BOUNTY_REFUND"),
            payload_key="bounty_id",
            payload_id=bounty_id,
            chain_id=chain_id,
        ):
            pending.setdefault(str(pending_tx_type(row)), []).append(row)
    except _OPS_ERRORS:
        pending_error = True
    state = "sealed" if found else ("pending" if pending else None)
    output(
        # #2451: `found` distinguishes "no BOUNTY_* rows for this id" from
        # a known bounty — an empty transactions map alone was ambiguous.
        # #2507: `truncated` marks a scan that hit its budget — found:false
        # then means "not seen in the scanned window", not "absent".
        {
            "bounty_id": bounty_id,
            "found": bool(found),
            "truncated": truncated,
            "deadline_height": deadline_height,
            "state": state,
            "pending_lookup_failed": pending_error,
            "transactions": found,
            "pending_transactions": pending,
        },
        "json" if as_json else resolve_output_format(ctx),
        title=f"Bounty {bounty_id}",
    )
