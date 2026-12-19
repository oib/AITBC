"""Agent-staking commands for the V23-42 agent-economy surface.

These leaves call the operator-signed ``/rpc/agent-staking/*`` routes on the
blockchain node — a different surface from consensus ``/rpc/staking/*`` (the
``aitbc wallet stake``/``aitbc stake`` path). Every write body is signed by
the operator wallet: canonical JSON of the field dict → keccak256 →
secp256k1, verified on the node against ``AGENT_ECONOMICS_OPERATOR_ADDRESS``.

``status`` is a read leaf: agent-stake rows are node-local, so it reports the
on-chain STAKE_LOCK/STAKE_UNBOND/STAKE_RELEASE protocol transfers carrying
the stake id —
the consensus-visible part of the stake's lifecycle.
"""

from __future__ import annotations

import uuid
from decimal import Decimal
from typing import Any

import click
import httpx

from aitbc.exceptions import AITBCError
from aitbc.utils.units import format_ait, units_to_ait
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


# Amount-bearing keys the agent-staking RPCs return in base units
# (36,000,000 = 1 AIT): stake/create ``amount``, top-up ``amount`` (the
# delta) + ``added_amount`` + ``new_total``, and complete's released
# ``amount``. Display-only rewrite (#4876) — the signed wire body, node
# accounting and RPC contract are unchanged.
_STAKE_AMOUNT_FIELDS = ("amount", "added_amount", "new_total")


def _stake_amounts_ait(result: dict[str, Any], fmt: str) -> dict[str, Any]:
    """Render stake amounts in AIT for CLI output (text: ``5 AIT``; json: ``"5"``)."""
    shown = dict(result)
    for key in _STAKE_AMOUNT_FIELDS:
        value = shown.get(key)
        if isinstance(value, int) and not isinstance(value, bool):
            shown[key] = str(units_to_ait(value)) if fmt == "json" else format_ait(value)
    return shown


@click.group(
    name="agent-staking",
    epilog="""Examples:

  aitbc agent-staking stake --stake-id stake-1 --agent-wallet 0xAgent... --amount 100 --lock-days 30 --wallet-name operator

  aitbc agent-staking status --stake-id stake-1 --rpc-url http://localhost:8202""",
)
def agent_staking():
    """Manage agent-economy stakes (operator-signed /rpc/agent-staking routes)."""
    pass


@agent_staking.command(
    epilog="""Examples:

  aitbc agent-staking stake --stake-id stake-1 --agent-wallet 0xAgent... --amount 100 --lock-days 30

  aitbc agent-staking stake --agent-wallet 0xAgent... --amount 50 --metadata '{"label":"bot"}'"""
)
@click.option("--stake-id", "stake_id", default=None, help="Stake identifier (generated when omitted)")
@click.option("--agent-wallet", "agent_wallet", required=True, help="Agent wallet address the stake is locked for")
@click.option(
    "--user-address",
    "user_address",
    default=None,
    help="Staker address (defaults to the signing wallet's address)",
)
@click.option("--amount", "amount", required=True, type=DECIMAL, help="Amount to lock, in AIT")
@click.option("--lock-days", "lock_period", required=True, type=int, help="Lock period in days (1-3650)")
@click.option("--metadata", "metadata", default=None, help="Optional metadata string carried in the signed body")
@operator_options
@click.pass_context
def stake(ctx, stake_id, agent_wallet, user_address, amount: Decimal, lock_period, metadata, **kw):
    """Lock an agent stake (queues a STAKE_LOCK protocol transfer)."""
    fields = {
        "stake_id": stake_id or f"agent-stake-{uuid.uuid4().hex[:16]}",
        "user_address": user_address,
        "agent_wallet": agent_wallet,
        "amount": amount_to_units(amount),
        "lock_period": lock_period,
        "metadata": metadata,
    }
    post_signed(
        ctx,
        "/rpc/agent-staking/stake",
        fields,
        default_user_field="user_address",
        title="Agent Stake",
        result_transform=_stake_amounts_ait,
        **kw,
    )


@agent_staking.command(
    epilog="""Example:

  aitbc agent-staking add --stake-id stake-1 --amount 25 --wallet-name operator"""
)
@click.option("--stake-id", "stake_id", required=True, help="Stake identifier to top up")
@click.option("--amount", "amount", required=True, type=DECIMAL, help="Additional amount to lock, in AIT")
@click.option("--user-address", "user_address", default=None, help="Staker address (defaults to the signing wallet)")
@operator_options
@click.pass_context
def add(ctx, stake_id, amount: Decimal, user_address, **kw):
    """Top up an active agent stake (queues another STAKE_LOCK)."""
    fields = {"stake_id": stake_id, "additional_amount": amount_to_units(amount), "user_address": user_address}
    post_signed(
        ctx,
        f"/rpc/agent-staking/stake/{stake_id}/add",
        fields,
        default_user_field="user_address",
        title="Stake Top-Up",
        result_transform=_stake_amounts_ait,
        **kw,
    )


@agent_staking.command(
    epilog="""Example:

  aitbc agent-staking unbond --stake-id stake-1 --wallet-name operator"""
)
@click.option("--stake-id", "stake_id", required=True, help="Stake identifier to unbond")
@click.option("--user-address", "user_address", default=None, help="Staker address (defaults to the signing wallet)")
@operator_options
@click.pass_context
def unbond(ctx, stake_id, user_address, **kw):
    """Start unbonding an agent stake once its lock period expired."""
    fields = {"stake_id": stake_id, "user_address": user_address}
    post_signed(
        ctx,
        f"/rpc/agent-staking/stake/{stake_id}/unbond",
        fields,
        default_user_field="user_address",
        title="Unbond",
        result_transform=_stake_amounts_ait,
        **kw,
    )


@agent_staking.command(
    epilog="""Example:

  aitbc agent-staking complete --stake-id stake-1 --wallet-name operator"""
)
@click.option("--stake-id", "stake_id", required=True, help="Unbonding stake identifier to complete")
@click.option("--user-address", "user_address", default=None, help="Staker address (defaults to the signing wallet)")
@operator_options
@click.pass_context
def complete(ctx, stake_id, user_address, **kw):
    """Complete an unbonded agent stake (queues the STAKE_RELEASE payout)."""
    fields = {"stake_id": stake_id, "user_address": user_address}
    post_signed_resolved(
        ctx,
        f"/rpc/agent-staking/stake/{stake_id}/complete",
        fields,
        default_user_field="user_address",
        title="Stake Release",
        result_transform=_stake_amounts_ait,
        **kw,
    )


@agent_staking.command(
    epilog="""Example:

  aitbc agent-staking performance --stake-id stake-1 --memo 'uptime 99.9%' --wallet-name operator"""
)
@click.option("--stake-id", "stake_id", default=None, help="Stake identifier the memo belongs to")
@click.option("--agent-wallet", "agent_wallet", default=None, help="Agent wallet the memo belongs to")
@click.option("--memo", "memo", required=True, help="Free-form performance note stored in the memo payload")
@operator_options
@click.pass_context
def performance(ctx, stake_id, agent_wallet, memo, **kw):
    """Record a performance memo for a stake or agent wallet."""
    if not stake_id and not agent_wallet:
        raise click.UsageError("pass --stake-id or --agent-wallet so the memo has an external id")
    fields = {"stake_id": stake_id, "agent_wallet": agent_wallet, "memo": memo}
    post_signed(ctx, "/rpc/agent-staking/performance", fields, title="Performance Memo", **kw)


@agent_staking.command(
    epilog="""Example:

  aitbc agent-staking distribute --agent-wallet 0xAgent... --memo 'epoch 42 payout' --wallet-name operator"""
)
@click.option("--agent-wallet", "agent_wallet", required=True, help="Agent wallet the distribution memo belongs to")
@click.option("--memo", "memo", required=True, help="Free-form distribution note stored in the memo payload")
@operator_options
@click.pass_context
def distribute(ctx, agent_wallet, memo, **kw):
    """Record an earnings-distribution memo for an agent wallet."""
    fields = {"agent_wallet": agent_wallet, "memo": memo}
    post_signed(
        ctx,
        f"/rpc/agent-staking/agents/{agent_wallet}/distribute",
        fields,
        title="Distribution Memo",
        **kw,
    )


@agent_staking.command(
    epilog="""Example:

  aitbc agent-staking claim --stake-id stake-1 --wallet-name operator"""
)
@click.option("--stake-id", "stake_id", required=True, help="Stake identifier the rewards claim refers to")
@click.option("--memo", "memo", default=None, help="Optional note stored in the claim memo payload")
@operator_options
@click.pass_context
def claim(ctx, stake_id, memo, **kw):
    """Record a rewards-claim memo for an agent stake."""
    fields = {"stake_id": stake_id, "memo": memo}
    post_signed(ctx, "/rpc/agent-staking/claim-rewards", fields, title="Claim Memo", **kw)


def _sealed_kind(tx_type: str, tx: dict[str, Any]) -> str:
    """Lifecycle tag for a sealed protocol-transfer row.

    #2456: top-ups seal as STAKE_LOCK too — distinguish them by the
    additional_amount marker the node puts in the payload. #2733 adds the
    unbond marker so the unbonding window is visible between lock and
    release.
    """
    if tx_type == "STAKE_RELEASE":
        return "release"
    if tx_type == "STAKE_UNBOND":
        return "unbond"
    return "topup" if (tx.get("payload") or {}).get("additional_amount") is not None else "lock"


def _pending_kind(rtype: str) -> str:
    """Lifecycle tag for a pooled mempool row (same vocabulary as sealed)."""
    if rtype == "STAKE_RELEASE":
        return "release"
    if rtype == "STAKE_UNBOND":
        return "unbond"
    return "lock"


@agent_staking.command(
    epilog="""Examples:

  aitbc agent-staking status --stake-id stake-1

  aitbc agent-staking status --stake-id stake-1 --rpc-url http://node2.example.net:8202 --json"""
)
@click.option("--stake-id", "stake_id", required=True, help="Stake identifier to look up on-chain")
@click.option("--chain-id", "chain_id", default=None, help="Chain ID to query (defaults to the node's)")
@click.option("--rpc-url", "rpc_url", default=None, help="Blockchain RPC URL (overrides config)")
@click.option("--limit", "limit", default=5000, type=int, help="Max transactions scanned per type")
@click.option("--json", "as_json", is_flag=True, help="Emit the result as JSON")
@click.pass_context
def status(ctx, stake_id, chain_id, rpc_url, limit, as_json):
    """Show the on-chain lock/release transfers recorded for an agent stake."""
    rpc = resolve_rpc_url(ctx, rpc_url)
    client = AITBCHTTPClient(base_url=rpc, timeout=15)
    found: dict[str, Any] = {}
    truncated = False
    for tx_type in ("STAKE_LOCK", "STAKE_RELEASE", "STAKE_UNBOND"):
        try:
            # #2507: page with before_id until the id's rows are found or the
            # scan budget/history ends — a single newest-N window read
            # empty for ids older than the window.
            matches, hit_cap = scan_transactions_for_payload_id(
                client,
                transaction_type=tx_type,
                payload_key="agent_stake_id",
                payload_id=stake_id,
                chain_id=chain_id,
                limit=limit,
            )
        except _OPS_ERRORS as e:
            abort(ctx, f"/rpc/transactions lookup failed: {e}", from_exception=e)
        truncated = truncated or hit_cap
        for tx in matches:
            tx["kind"] = _sealed_kind(tx_type, tx)
        if matches:
            found[tx_type] = matches
    # #2457: a queued-but-unsealed STAKE_* transfer is invisible to the
    # sealed scan above — surface it from the mempool so `state` can say
    # pending|sealed instead of reading as absent until the next block.
    pending: dict[str, list[dict[str, Any]]] = {}
    pending_error = False
    try:
        for row in pending_protocol_matches(
            client,
            tx_types=("STAKE_LOCK", "STAKE_RELEASE", "STAKE_UNBOND"),
            payload_key="agent_stake_id",
            payload_id=stake_id,
            chain_id=chain_id,
        ):
            rtype = str(pending_tx_type(row))
            entry = dict(row)
            entry["kind"] = _pending_kind(rtype)
            pending.setdefault(rtype, []).append(entry)
    except _OPS_ERRORS:
        pending_error = True
    state = "sealed" if found else ("pending" if pending else None)
    output(
        # #2507: `truncated` marks a scan that hit its budget — an empty
        # transactions map then means "not seen in the window", not "absent".
        {
            "stake_id": stake_id,
            "truncated": truncated,
            "state": state,
            "pending_lookup_failed": pending_error,
            "transactions": found,
            "pending_transactions": pending,
        },
        "json" if as_json else resolve_output_format(ctx),
        title=f"Agent stake {stake_id}",
    )
