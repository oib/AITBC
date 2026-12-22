"""Staking wallet commands"""

import json
import logging
import os
import time
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import uuid4

import click

from aitbc.exceptions import AITBCError
from aitbc.utils.units import DEFAULT_TX_FEE_AIT, ait_to_units, units_to_ait

from aitbc.crypto.signature_recovery import canonical_address
from aitbc.utils.validation import validate_address

from ...config import get_config
from ...utils.fee_guard import ALLOW_HIGH_FEE_OPTION, validate_tx_fee
from ...utils.wallet_secret import resolve_wallet_password, wallet_password_options
from ...utils import DECIMAL, error, output, success
from ...utils.error_handling import CLIError, NotFoundError, abort
from ...utils.http_client import AITBCHTTPClient, http_error_detail, retired_surface_message
from ...utils.money import wallet_ledger_balance as _wallet_ledger_balance
from ...utils.wallet_paths import (
    find_wallet_file_report,
    wallet_not_found_message,
    wallet_write_restricted_message,
)
from . import _emit_wallet_path_note, _load_wallet, _resave_wallet, wallet

# Expected failure surface for the liquidity-submit fallbacks below (#1860):
# aitbc/CLI error hierarchies plus filesystem, crypto-shape and data-shape
# builtins. click.Abort/click.ClickException keep their own earlier clauses.
_LIQUIDITY_TX_ERRORS = (
    AITBCError,
    CLIError,
    OSError,
    ArithmeticError,
    ValueError,
    KeyError,
    TypeError,
    AttributeError,
    RuntimeError,
)

logger = logging.getLogger(__name__)

LIQUIDITY_FEE_DEFAULT_AIT = DEFAULT_TX_FEE_AIT


def wallet_override_options(f):
    """Add command-level ``--wallet-name``/``--wallet-path``/``--rpc-url``.

    The ``aitbc wallet`` group resolves the wallet before the subcommand runs,
    and every resolution failure in this module tells the operator to ``pass
    --wallet-path <file>``, ``pass --chain-id`` or ``point --rpc-url at a
    serving node`` — options click rejects at subcommand position. These
    mirrors accept them there and rebind through the group's own callback so
    precedence stays identical.
    """
    f = click.option("--chain-id", "chain_id_override", default=None, help="Chain ID to sign with (skips auto-detection)")(f)
    f = click.option(
        "--rpc-url", "rpc_url_override", default=None, help="Blockchain RPC URL (overrides the group/config resolution)"
    )(f)
    f = click.option(
        "--wallet-path", "wallet_path_override", default=None, help="Direct path to wallet file (overrides --wallet-name)"
    )(f)
    f = click.option(
        "--wallet-name", "wallet_name_override", default=None, help="Wallet name (overrides the group-level value)"
    )(f)
    return f


def _rebind_wallet_overrides(
    ctx: click.Context,
    wallet_name_override: str | None,
    wallet_path_override: str | None,
    rpc_url_override: str | None,
    chain_id_override: str | None,
) -> None:
    """Apply command-level wallet/rpc/chain overrides like the group callback."""
    if rpc_url_override:
        ctx.obj["rpc_url"] = rpc_url_override
    if chain_id_override:
        # Same meaning as the group flag: an explicit chain id wins over
        # detection everywhere downstream (_get_chain_id honors it).
        ctx.obj["chain_id_explicit"] = chain_id_override
        ctx.obj["chain_id"] = chain_id_override
    if wallet_name_override or wallet_path_override:
        ctx.invoke(
            wallet,
            wallet_name=wallet_name_override,
            wallet_path=wallet_path_override,
            use_daemon=ctx.obj.get("use_daemon", True),
            chain_id=ctx.obj.get("chain_id_explicit"),
        )


def _brand_token_symbol() -> str:
    """Return the active brand token symbol, falling back to the default."""
    try:
        from aitbc_agent_core import get_active_brand

        return get_active_brand().token_symbol
    # brand package optional; default symbol fallback
    except Exception as e:  # noqa: BLE001
        logger.debug("brand lookup failed, using default symbol: %s", type(e).__name__)
        return "AITBC"


def _get_rpc_url(ctx: click.Context) -> str:
    """Resolve the blockchain RPC URL, preferring the wallet command override."""
    rpc_url = ctx.obj.get("rpc_url") if ctx.obj else None
    if not rpc_url:
        config = get_config()
        rpc_url = getattr(config, "blockchain_rpc_url", None) or "http://localhost:8202"
    return rpc_url


def _get_chain_id(ctx: click.Context, rpc_url: str) -> str:
    """Resolve the chain id to sign with; abort when nothing reliable answers.

    An explicit ``--chain-id`` or CHAIN_ID wins over the lookup. The group's
    earlier resolution is reused only when it ran against the same ``rpc_url``
    the transaction will be submitted to (``ctx.obj["chain_id_rpc_url"]``);
    anything else gets a strict probe of ``rpc_url`` — a chain id detected
    from a different node may not be the chain this node serves.
    """
    obj = ctx.obj or {}
    explicit = obj.get("chain_id_explicit") or os.getenv("CHAIN_ID")
    if explicit:
        return explicit
    resolved = obj.get("chain_id") or ""
    if resolved and obj.get("chain_id_rpc_url") == rpc_url:
        return str(resolved)
    try:
        from ...utils.chain_id import get_chain_id

        return get_chain_id(rpc_url, override=None, timeout=5, strict=True)
    except Exception as e:
        error(f"Chain ID lookup via {rpc_url} failed: {e}. Pass --chain-id or point --rpc-url at a serving node")
        raise click.Abort() from e


def _liquidity_stake(ctx: click.Context, address: str, stake_id: str) -> tuple[dict[str, Any] | None, bool]:
    """Look up ``stake_id`` for ``address``; returns ``(stake, lookup_ok)``.

    ``lookup_ok`` is False when the ``/rpc/liquidity/stakes/{address}`` read
    itself failed — callers then keep the flag-provided ``--pool`` and a
    zero ``payload.amount`` rather than block the write. A successful read
    that does not list the stake returns ``(None, True)`` so callers can
    refuse a doomed submission instead of letting it die on-chain (#2739).
    """
    try:
        rpc_url = _get_rpc_url(ctx)
        chain_id = _get_chain_id(ctx, rpc_url)
        data = AITBCHTTPClient(base_url=rpc_url, timeout=10).get(f"/rpc/liquidity/stakes/{address}?chain_id={chain_id}")
        stakes = (data or {}).get("stakes")
        if not isinstance(stakes, list):
            return None, False
        for stake in stakes:
            if stake.get("stake_id") == stake_id:
                return stake, True
        return None, True
    # lookup failure must not block the write path
    except Exception as e:  # noqa: BLE001
        logger.debug("liquidity stake lookup failed for %s: %s", stake_id, e)
    return None, False


def _liquidity_stake_lock_or_abort(ctx: click.Context, stake: dict[str, Any] | None) -> None:
    """Refuse ``liquidity-unstake`` while the stake's lock window is open (#4964).

    The node rejects a locked ``LIQUIDITY_WITHDRAW`` at apply, but the
    post-submit probe only sees the pending mempool entry — without this
    preflight the command prints "Submitted ..." exit 0 for a transaction
    the proposer will reject. Advisory like ``_stake_release_preflight``:
    a missing or unparsable ``locked_until`` defers to the write path.
    """
    if not stake:
        return
    locked_until = stake.get("locked_until")
    if not locked_until:
        return
    try:
        expiry = datetime.fromisoformat(str(locked_until))
    except (TypeError, ValueError):
        return
    if expiry.tzinfo is None:
        expiry = expiry.replace(tzinfo=UTC)
    if expiry > datetime.now(UTC):
        abort(
            ctx,
            f"Liquidity stake {stake.get('stake_id')} is still locked until {locked_until} "
            "— the lock period has not expired; `liquidity-unstake` refuses until then",
        )


def _liquidity_claimable_or_abort(ctx: click.Context, stake: dict[str, Any] | None) -> None:
    """Refuse ``liquidity-claim`` when the stake shows no pending rewards (#4965).

    Apply treats a zero-reward claim as a fee-burning no-op
    (``(True, "No rewards to claim")``) — the CLI's "Submitted ..."
    success line then implies a reward claim that moved nothing. Advisory
    like the other stake preflights: a missing or unparsable
    ``rewards_pending`` defers to the write path; rewards accruing
    between the read and seal still land, so the check only refuses a
    claim that is empty right now.
    """
    if not stake:
        return
    raw = stake.get("rewards_pending")
    if raw is None:
        return
    try:
        pending_units = int(Decimal(str(raw)))
    except (ArithmeticError, TypeError, ValueError):
        return
    if pending_units <= 0:
        abort(
            ctx,
            f"Liquidity stake {stake.get('stake_id')} has no pending rewards "
            "— a claim would pay the fee for nothing; retry once rewards accrue "
            "(`aitbc liquidity stakes` shows rewards_pending)",
        )


def _liquidity_stake_or_abort(
    ctx: click.Context,
    address: str,
    stake_id: str,
    pool: str,
    *,
    for_withdraw: bool = False,
    for_claim: bool = False,
) -> tuple[str, int]:
    """Resolve ``(pool_id, principal_units)`` for a liquidity stake.

    The stake's own ``pool_id`` wins over ``--pool`` — apply rejects
    ``stake.pool_id != payload.pool_id`` as "does not belong to sender"
    (#2739: stakes live under their deposit-time pool, not the flag
    default). Aborts when the lookup succeeds but the stake is absent;
    on lookup failure falls back to ``(pool, 0)`` — ``payload.amount``
    must always be present because the node injects ``amount`` into the
    signed payload when it is missing, which invalidates the signature
    (#2739: omitted amount -> 403 "Invalid transaction signature").
    ``for_withdraw`` additionally refuses a still-locked stake (#4964);
    claims stay allowed while locked because locking is what earns the
    boosted rate. ``for_claim`` refuses a stake with no pending rewards
    (#4965).
    """
    stake, lookup_ok = _liquidity_stake(ctx, address, stake_id)
    if lookup_ok and stake is None:
        abort(ctx, f"Liquidity stake {stake_id} not found for {address} — check `aitbc liquidity stakes --address {address}`")
    if for_withdraw:
        _liquidity_stake_lock_or_abort(ctx, stake)
    if for_claim:
        _liquidity_claimable_or_abort(ctx, stake)
    if stake is None:
        return pool, 0
    try:
        amount = int(stake["amount"])
    except (KeyError, TypeError, ValueError):
        amount = 0
    return str(stake.get("pool_id") or pool), amount


def _get_account_nonce(http_client: AITBCHTTPClient, address: str, chain_id: str) -> int:
    """Fetch the sealed on-chain nonce for an address.

    Aborts when the lookup fails — a failed lookup must not mean nonce 0: the
    wrong nonce produces an already-signed transaction the chain refuses.
    This stays sealed-only: the ``/rpc/staking/stake`` and
    ``/rpc/staking/unstake`` ``sign_data`` nonce must equal the account's
    sealed nonce or the node rejects the request as stale (#2398).
    """
    try:
        account = http_client.get(f"/rpc/account/{address}?chain_id={chain_id}")
        nonce = account.get("nonce")
        if nonce is None:
            raise ValueError(f"/rpc/account/{address} response carried no nonce")
        return int(nonce)
    except Exception as e:
        error(
            f"Nonce lookup for {address} via {http_client.base_url} failed: {e}. "
            "Check the node is serving this account or pass --rpc-url"
        )
        raise click.Abort() from e


def _get_next_tx_nonce(
    http_client: AITBCHTTPClient,
    address: str,
    chain_id: str,
    *,
    require_nonce_view: bool = False,
) -> int:
    """Pending-aware nonce for a transaction this wallet is about to sign (#2395/#2398).

    The sealed account nonce does not move while the wallet's earlier txs
    sit in the mempool; signing it again collides on the occupied slot.
    ``require_nonce_view`` demands the node's rejection-aware classification
    (#2745) — used when the tx carries an ``attempt_id`` retry marker.
    """
    from ...utils.nonce import pending_nonce_floor

    sealed = _get_account_nonce(http_client, address, chain_id)
    floor = pending_nonce_floor(http_client, address, sealed, chain_id, require_nonce_view=require_nonce_view)
    return floor if floor is not None else sealed


def _sign_transaction(wallet_data: dict[str, Any], tx: dict[str, Any]) -> str:
    """Sign a transaction dict with the wallet's private key."""
    from eth_keys import keys
    from eth_utils import keccak

    private_key = wallet_data.get("private_key")
    if not private_key:
        raise click.ClickException("Wallet private key is not available")

    if private_key.startswith("0x"):
        private_key = private_key[2:]
    pk = keys.PrivateKey(bytes.fromhex(private_key))

    signed = {k: v for k, v in tx.items() if k != "signature"}
    message = json.dumps(signed, sort_keys=True, separators=(",", ":")).encode()
    signature = pk.sign_msg_hash(keccak(message))
    return signature.to_bytes().hex()


def _submit_liquidity_transaction(
    ctx: click.Context,
    wallet_data: dict[str, Any],
    tx: dict[str, Any],
) -> str:
    """Sign and submit a LIQUIDITY_* transaction, returning the tx hash."""

    rpc_url = _get_rpc_url(ctx)
    chain_id = _get_chain_id(ctx, rpc_url)
    address = canonical_address(wallet_data["address"])

    http_client = AITBCHTTPClient(base_url=rpc_url, timeout=10)
    tx["nonce"] = _get_next_tx_nonce(
        http_client,
        address,
        chain_id,
        require_nonce_view="attempt_id" in tx.get("payload", {}),
    )
    tx["chain_id"] = chain_id
    tx["signature"] = _sign_transaction(wallet_data, tx)

    # #4433: ambiguous post-send outcomes abort inside with the precomputed
    # hash — the node may have accepted the tx; a blind retry double-pays.
    # The nonce-lookup client (timeout=10) is reused for the submit.
    from ...utils.tx_submit import submit_signed_tx

    result = submit_signed_tx(ctx, http_client, tx, endpoint="/rpc/transaction")
    tx_hash = result.get("transaction_hash")
    if not tx_hash:
        raise click.ClickException(f"Transaction submission failed: {result}")
    # #2361: the node reports whether the tx actually reached a proposing
    # host's mempool — a failed relay on a non-proposing node strands the
    # tx (and its nonce slot) until mempool expiry.
    warning = result.get("warning")
    if warning:
        click.echo(f"Warning: {warning}", err=True)
    # #2745: the tx hash is content-deterministic — resubmitting a tx the
    # chain already rejected rebuilds the identical hash, and the node now
    # reports a live pending resubmission ahead of the stale rejected row.
    # A bare status="rejected" answer therefore means this exact transaction
    # is dead; fail loudly instead of letting the caller echo it as submitted.
    try:
        record = http_client.get(f"/rpc/transaction/{tx_hash}?chain_id={chain_id}")
    # status probe is advisory; admission already succeeded
    except Exception as e:  # noqa: BLE001
        logger.debug("post-submit tx status probe failed for %s: %s", tx_hash, e)
        record = None
    if isinstance(record, dict) and record.get("status") == "rejected":
        raise click.ClickException(
            f"Transaction {tx_hash} was previously rejected on-chain and is not pending — "
            "the resubmission did not take; check `aitbc transactions status "
            f"{tx_hash}` before retrying"
        )
    return str(tx_hash)


def _sign_staking_message(wallet_data: dict[str, Any], sign_data: dict[str, Any]) -> str:
    """Sign the canonical JSON of sign_data with the wallet's private key."""
    from aitbc.crypto.crypto import sign_transaction_hash
    from eth_utils import keccak

    private_key = wallet_data.get("private_key")
    if not private_key:
        raise click.ClickException("Wallet private key is not available")

    message = json.dumps(sign_data, sort_keys=True, separators=(",", ":")).encode()
    message_hash = keccak(message).hex()
    return sign_transaction_hash(message_hash, str(private_key))


def _http_error_detail(exc: BaseException) -> str | None:
    """Extract the FastAPI ``detail`` message from a wrapped HTTP error.

    Delegates to the shared helper; kept as a thin wrapper so existing call
    sites read ``detail or e`` without a new import name.
    """
    return http_error_detail(exc)


def _stake_release_preflight(
    http_client: AITBCHTTPClient, address: str, chain_id: str, stake_id: int
) -> tuple[str | None, str | None]:
    """Pre-flight an on-chain unstake before submitting the release.

    Returns ``(error, locked_until)``: ``error`` is a human-readable reason
    the release cannot proceed (the stake is absent/inactive or still inside
    its lock window); ``locked_until`` is the stake's lock expiry when the
    node reports it. On any lookup failure both are None so the write path
    stays authoritative — the node still rejects an invalid release itself.
    """
    try:
        info = http_client.get(f"/rpc/staking/{address}?chain_id={chain_id}")
    # lookup failure leaves the write path authoritative
    except Exception as e:  # noqa: BLE001
        logger.debug("staking info lookup failed: %s", type(e).__name__)
        return None, None
    active: dict[int, dict[str, Any]] = {}
    for s in info.get("active_stakes") or []:
        try:
            active[int(s.get("stake_id"))] = s
        except (TypeError, ValueError):
            continue
    entry = active.get(stake_id)
    if entry is None:
        return (
            f"no active stake {stake_id} found for this wallet on {chain_id} (already withdrawn or unknown to this node)",
            None,
        )
    locked_until = entry.get("locked_until")
    if locked_until:
        try:
            expiry = datetime.fromisoformat(str(locked_until))
            if expiry.tzinfo is None:
                expiry = expiry.replace(tzinfo=UTC)
            if expiry > datetime.now(UTC):
                return (
                    f"stake {stake_id} is still locked until {locked_until} — the lock (unbonding) period has not expired",
                    str(locked_until),
                )
        except (TypeError, ValueError):
            pass  # unparsable timestamp — let the node decide
    return None, str(locked_until) if locked_until else None


@wallet.command(
    epilog="""Examples:

  aitbc wallet stake --amount 100 --duration 30"""
)
@click.option("--amount", "amount", required=True, type=DECIMAL, help="Amount of AIT.")
@click.option("--duration", type=int, default=30, help="Staking duration in days")
@click.pass_context
@wallet_password_options
@wallet_override_options
def stake(
    ctx,
    amount: Decimal,
    duration: int,
    password: str | None,
    password_file: str | None,
    password_stdin: bool,
    wallet_name_override: str | None,
    wallet_path_override: str | None,
    rpc_url_override: str | None,
    chain_id_override: str | None,
):
    """Stake AITBC tokens on the blockchain for a configurable duration."""
    _rebind_wallet_overrides(ctx, wallet_name_override, wallet_path_override, rpc_url_override, chain_id_override)
    wallet_name = ctx.obj["wallet_name"]
    wallet_path = ctx.obj["wallet_sign_path"]

    if not wallet_path.exists():
        abort(None, wallet_not_found_message(find_wallet_file_report(wallet_name)))

    resolved_password = resolve_wallet_password(
        wallet_name,
        password=password,
        password_file=password_file,
        password_stdin=password_stdin,
        allow_unencrypted=True,
        wallet_path=Path(wallet_path) if str(wallet_path) else None,
        ctx=ctx,
    )
    _emit_wallet_path_note(ctx)
    wallet_data = _load_wallet(wallet_path, wallet_name, password=resolved_password)
    sender_address = wallet_data["address"]

    hex_address = canonical_address(sender_address)
    if not validate_address(hex_address):
        abort(None, f"Invalid sender address: {sender_address}")
    rpc_url = _get_rpc_url(ctx)
    chain_id = _get_chain_id(ctx, rpc_url)

    http_client = AITBCHTTPClient(base_url=rpc_url, timeout=30)
    amount_seconds = ait_to_units(amount)
    # The node requires the signed message to carry the account nonce and a
    # fresh timestamp so a captured signature cannot be replayed later.
    nonce = _get_account_nonce(http_client, hex_address, chain_id)
    timestamp = int(time.time())
    sign_data = {
        "address": hex_address.lower().strip(),
        "amount": amount_seconds,
        "chain_id": chain_id,
        "action": "stake",
        "nonce": nonce,
        "timestamp": timestamp,
        # #5031: lock_days joins the signed message so a captured auth cannot
        # be re-enveloped with a griefing lock window — the node binds the
        # payload's lock_days to the signed one.
        "lock_days": duration,
    }

    try:
        signature = _sign_staking_message(wallet_data, sign_data)
    except click.ClickException as e:
        abort(None, str(e))

    stake_data = {
        "address": hex_address,
        "amount": amount_seconds,
        "lock_days": duration,
        "chain_id": chain_id,
        "nonce": nonce,
        "timestamp": timestamp,
        "signature": signature,
    }

    try:
        result = http_client.post("/rpc/staking/stake", json=stake_data)

        success(f"Submitted a stake of {amount} {_brand_token_symbol()} for {duration} days")
        # The node no longer debits the balance in the request. It queues a
        # STAKE_LOCK transfer that is applied when the next block includes it,
        # so there is no post-stake balance to report here -- show the
        # transaction to follow instead. The key is emitted only when the
        # node returns one: ``or 0`` used to fabricate remaining_balance
        # "0" and read as a drained wallet (#4658).
        out = {
            "wallet": wallet_name,
            "stake_id": result.get("stake_id"),
            "amount": str(amount),
            "duration_days": duration,
            "locked_until": result.get("locked_until"),
            "transaction_hash": result.get("transaction_hash"),
            "chain_id": chain_id,
        }
        remaining = result.get("remaining_balance")
        if remaining is not None:
            out["remaining_balance"] = str(units_to_ait(remaining))
        output(out, ctx.obj.get("output_format", "table"))
    except Exception as e:
        retired = retired_surface_message(e)
        if retired is not None:
            error(f"Retired RPC surface: {retired}")
        else:
            detail = _http_error_detail(e)
            error(f"Error staking tokens: {detail or e}")
        raise click.Abort() from e


@wallet.command(
    epilog="""Examples:

  aitbc wallet unstake --stake-id 42"""
)
@click.option("--stake-id", "stake_id", required=True, help="Numeric stake ID returned by 'stake'.")
@click.pass_context
@wallet_password_options
@wallet_override_options
def unstake(
    ctx,
    stake_id: str,
    password: str | None,
    password_file: str | None,
    password_stdin: bool,
    wallet_name_override: str | None,
    wallet_path_override: str | None,
    rpc_url_override: str | None,
    chain_id_override: str | None,
):
    """Unstake tokens and withdraw the principal for the given stake ID."""
    _rebind_wallet_overrides(ctx, wallet_name_override, wallet_path_override, rpc_url_override, chain_id_override)
    wallet_name = ctx.obj["wallet_name"]
    wallet_path = ctx.obj["wallet_sign_path"]

    if not wallet_path.exists():
        abort(None, wallet_not_found_message(find_wallet_file_report(wallet_name)))

    resolved_password = resolve_wallet_password(
        wallet_name,
        password=password,
        password_file=password_file,
        password_stdin=password_stdin,
        allow_unencrypted=True,
        wallet_path=Path(wallet_path) if str(wallet_path) else None,
        ctx=ctx,
    )
    _emit_wallet_path_note(ctx)
    wallet_data = _load_wallet(wallet_path, wallet_name, password=resolved_password)
    sender_address = wallet_data["address"]

    hex_address = canonical_address(sender_address)
    if not validate_address(hex_address):
        abort(None, f"Invalid sender address: {sender_address}")
    rpc_url = _get_rpc_url(ctx)
    chain_id = _get_chain_id(ctx, rpc_url)

    try:
        stake_id_int = int(stake_id)
    except ValueError:
        error(f"Invalid stake ID '{stake_id}': expected the numeric stake_id returned by 'stake'")
        raise click.Abort() from None
    http_client = AITBCHTTPClient(base_url=rpc_url, timeout=30)
    nonce = _get_account_nonce(http_client, hex_address, chain_id)
    timestamp = int(time.time())
    sign_data = {
        "address": hex_address.lower().strip(),
        "stake_id": stake_id_int,
        "chain_id": chain_id,
        "action": "unstake",
        "nonce": nonce,
        "timestamp": timestamp,
    }

    try:
        signature = _sign_staking_message(wallet_data, sign_data)
    except click.ClickException as e:
        abort(None, str(e))

    unstake_data = {
        "address": hex_address,
        "stake_id": stake_id_int,
        "chain_id": chain_id,
        "nonce": nonce,
        "timestamp": timestamp,
        "signature": signature,
    }

    try:
        locked_until = None
        block_reason, locked_until = _stake_release_preflight(http_client, hex_address, chain_id, stake_id_int)
        if block_reason:
            error(f"Cannot unstake: {block_reason}")
            raise click.Abort()
        result = http_client.post("/rpc/staking/unstake", json=unstake_data)

        success(f"Submitted an unstake of stake {stake_id}")
        # As with staking, the credit lands when the STAKE_RELEASE transfer is
        # included in a block, so report the transaction rather than a balance.
        result_out = {
            "wallet": wallet_name,
            "stake_id": stake_id,
            "amount": str(units_to_ait(result.get("amount", 0))),
            "transaction_hash": result.get("transaction_hash"),
            "status": result.get("status"),
            "chain_id": chain_id,
        }
        if locked_until:
            result_out["locked_until"] = locked_until
        output(result_out, ctx.obj.get("output_format", "table"))
    except click.Abort:
        raise
    except Exception as e:
        retired = retired_surface_message(e)
        if retired is not None:
            error(f"Retired RPC surface: {retired}")
        else:
            detail = _http_error_detail(e)
            error(f"Error unstaking tokens: {detail or e}")
        raise click.Abort() from e


@wallet.command(
    name="staking-info",
    epilog="""Examples:

  aitbc wallet staking-info

  aitbc wallet staking-info --address 0x1234...""",
)
@click.option("--address", "address_override", default=None, help="Query this address instead of the active wallet")
@click.pass_context
@wallet_password_options
@wallet_override_options
def staking_info(
    ctx,
    address_override: str | None,
    password: str | None,
    password_file: str | None,
    password_stdin: bool,
    wallet_name_override: str | None,
    wallet_path_override: str | None,
    rpc_url_override: str | None,
    chain_id_override: str | None,
):
    """Show current staking information and rewards from the blockchain RPC."""
    _rebind_wallet_overrides(ctx, wallet_name_override, wallet_path_override, rpc_url_override, chain_id_override)
    wallet_name = ctx.obj["wallet_name"]
    wallet_path = ctx.obj["wallet_sign_path"]

    if address_override:
        sender_address = address_override
        wallet_name = "(by address)"
    else:
        if not wallet_path.exists():
            abort(None, wallet_not_found_message(find_wallet_file_report(wallet_name)))

        resolved_password = resolve_wallet_password(
            wallet_name,
            password=password,
            password_file=password_file,
            password_stdin=password_stdin,
            allow_unencrypted=True,
            wallet_path=Path(wallet_path) if str(wallet_path) else None,
            ctx=ctx,
        )
        _emit_wallet_path_note(ctx)
        wallet_data = _load_wallet(wallet_path, wallet_name, password=resolved_password)
        sender_address = wallet_data["address"]

    hex_address = canonical_address(sender_address)
    if not validate_address(hex_address):
        abort(None, f"Invalid sender address: {sender_address}")
    rpc_url = _get_rpc_url(ctx)
    chain_id = _get_chain_id(ctx, rpc_url)

    try:
        http_client = AITBCHTTPClient(base_url=rpc_url, timeout=30)
        result = http_client.get(f"/rpc/staking/{hex_address}?chain_id={chain_id}")

        output(
            {
                "wallet": wallet_name,
                "address": sender_address,
                "chain_id": chain_id,
                "total_staked": str(units_to_ait(result.get("total_staked", 0))),
                "active_stake_count": result.get("active_stake_count"),
                "active_stakes": [
                    {**s, "amount": str(units_to_ait(s.get("amount", 0)))} for s in result.get("active_stakes", [])
                ],
            },
            ctx.obj.get("output_format", "table"),
        )
    except Exception as e:
        detail = _http_error_detail(e)
        error(f"Error fetching staking info: {detail or e}")
        raise click.Abort() from e


@wallet.command(
    name="liquidity-stake",
    epilog="""Examples:

  aitbc wallet liquidity-stake --amount 50 --pool main --lock-days 7""",
)
@click.option("--amount", "amount", required=True, type=DECIMAL, help="Amount of AIT.")
@click.option("--pool", default="main", help="Liquidity pool name")
@click.option("--lock-days", type=int, default=0, help="Lock period in days (higher APY)")
@click.option("--fee", type=DECIMAL, default=DEFAULT_TX_FEE_AIT, help="Transaction fee in AIT")
@ALLOW_HIGH_FEE_OPTION
@click.pass_context
@wallet_password_options
@wallet_override_options
def liquidity_stake(
    ctx,
    amount: Decimal,
    pool: str,
    lock_days: int,
    fee: Decimal,
    allow_high_fee: bool,
    password: str | None,
    password_file: str | None,
    password_stdin: bool,
    wallet_name_override: str | None,
    wallet_path_override: str | None,
    rpc_url_override: str | None,
    chain_id_override: str | None,
):
    """Stake tokens into an on-chain liquidity pool to earn rewards."""
    validate_tx_fee(ctx, fee, allow_high_fee=allow_high_fee)
    if amount <= 0:
        error(f"Invalid amount: {amount} AIT (must be > 0)")
        ctx.exit(1)
        return
    _rebind_wallet_overrides(ctx, wallet_name_override, wallet_path_override, rpc_url_override, chain_id_override)
    wallet_name = ctx.obj["wallet_name"]
    # liquidity_stake re-saves the wallet file — configured-dir resolution only (CLI-6c).
    wallet_path = ctx.obj.get("wallet_path")
    if not wallet_path or not Path(wallet_path).exists():
        # #2448: route through abort() like stake/unstake — one exit class
        # (NotFoundError/2) and a JSON error object under --output json.
        # error_type pins NotFoundError: the write-restricted message says
        # "configured wallet directory", which keyword-categorisation would
        # otherwise read as a ConfigurationError (exit 3).
        abort(
            ctx,
            wallet_write_restricted_message(find_wallet_file_report(wallet_name)),
            error_type=NotFoundError,
        )

    resolved_password = resolve_wallet_password(
        wallet_name,
        password=password,
        password_file=password_file,
        password_stdin=password_stdin,
        allow_unencrypted=True,
        wallet_path=Path(wallet_path) if str(wallet_path) else None,
        ctx=ctx,
    )
    wallet_data = _load_wallet(Path(wallet_path), wallet_name, password=resolved_password)
    # The wallet file's ``balance`` field is a stale cache written at
    # creation/last save — a funded wallet reads Available:0 forever
    # (Refs #711). Sufficiency checks must hit the chain.
    hex_address = canonical_address(wallet_data["address"])
    balance = None
    try:
        account = AITBCHTTPClient(base_url=_get_rpc_url(ctx), timeout=10).get(f"/rpc/account/{hex_address}")
        if account.get("balance") is not None:
            balance = units_to_ait(int(account["balance"]))
    # balance probe failure falls back to the wallet cache
    except Exception as e:  # noqa: BLE001
        logger.debug("chain balance probe failed: %s", type(e).__name__)
    if balance is None:
        balance = _wallet_ledger_balance(wallet_data.get("balance", 0), balance_unit=wallet_data.get("balance_unit"))
    if balance < amount + fee:
        error(f"Insufficient balance. Available: {balance}, Required: {amount + fee}")
        ctx.exit(1)
        return
    amount_seconds = int(ait_to_units(amount))
    fee_seconds = int(ait_to_units(fee))

    tx = {
        "type": "LIQUIDITY_DEPOSIT",
        "from": hex_address,
        "to": _pool_main_address(),
        "amount": amount_seconds,
        "fee": fee_seconds,
        "payload": {
            "pool_id": pool,
            "lock_days": lock_days,
            "to": _pool_main_address(),
            "amount": amount_seconds,
        },
    }

    try:
        tx_hash = _submit_liquidity_transaction(ctx, wallet_data, tx)
    except click.Abort:
        raise
    except click.ClickException as e:
        error(str(e))
        ctx.exit(1)
        return
    except _LIQUIDITY_TX_ERRORS as e:
        detail = _http_error_detail(e)
        error(f"Error submitting liquidity deposit: {detail or e}")
        ctx.exit(1)
        return

    # Keep a local cache entry for convenience, but mark it as on-chain-backed.
    # #2361: the stake id is deterministic under v18+ apply rules —
    # ``liq_<tx_hash[:16]>`` — so the record can name it at submit time
    # instead of leaving null until someone reads chain state. `aitbc
    # liquidity stakes` remains the authoritative list.
    liq_record = {
        "stake_id": f"liq_{str(tx_hash)[:16]}",
        "pool": pool,
        "amount": str(amount),
        "lock_days": lock_days,
        "tx_hash": tx_hash,
        "status": "active",
    }
    wallet_data.setdefault("liquidity", []).append(liq_record)
    _resave_wallet(ctx, Path(wallet_path), wallet_data, resolved_password)

    success(f"Submitted liquidity deposit of {amount} AIT to pool '{pool}' (tx={tx_hash})")
    output(
        {
            "transaction_hash": tx_hash,
            "pool": pool,
            "amount": str(amount),
            "lock_days": lock_days,
            "fee": str(fee),
        },
        ctx.obj.get("output_format", "table"),
    )


@wallet.command(
    name="liquidity-claim",
    epilog="""Examples:

  aitbc wallet liquidity-claim --stake-id lstake-5678 --pool main""",
)
@click.option("--stake-id", "stake_id", required=True, help="Stake ID.")
@click.option("--pool", default="main", help="Liquidity pool name (must match the stake's pool)")
@click.option("--fee", type=DECIMAL, default=DEFAULT_TX_FEE_AIT, help="Transaction fee in AIT")
@ALLOW_HIGH_FEE_OPTION
@click.pass_context
@wallet_password_options
@wallet_override_options
def liquidity_claim(
    ctx,
    stake_id: str,
    pool: str,
    fee: Decimal,
    allow_high_fee: bool,
    password: str | None,
    password_file: str | None,
    password_stdin: bool,
    wallet_name_override: str | None,
    wallet_path_override: str | None,
    rpc_url_override: str | None,
    chain_id_override: str | None,
):
    """Claim accrued liquidity rewards for the given stake ID."""
    validate_tx_fee(ctx, fee, allow_high_fee=allow_high_fee)
    _rebind_wallet_overrides(ctx, wallet_name_override, wallet_path_override, rpc_url_override, chain_id_override)
    wallet_name = ctx.obj["wallet_name"]
    wallet_path = ctx.obj.get("wallet_sign_path")
    if not wallet_path or not Path(wallet_path).exists():
        abort(ctx, wallet_not_found_message(find_wallet_file_report(wallet_name)))

    resolved_password = resolve_wallet_password(
        wallet_name,
        password=password,
        password_file=password_file,
        password_stdin=password_stdin,
        allow_unencrypted=True,
        wallet_path=Path(wallet_path) if str(wallet_path) else None,
        ctx=ctx,
    )
    _emit_wallet_path_note(ctx)
    wallet_data = _load_wallet(Path(wallet_path), wallet_name, password=resolved_password)
    hex_address = canonical_address(wallet_data["address"])
    fee_seconds = int(ait_to_units(fee))

    # #2739: resolve the stake's own pool — apply rejects a pool_id that
    # differs from the stake's deposit-time pool, and the flag default
    # ("main") does not match stakes opened under other pools.
    stake_pool, _ = _liquidity_stake_or_abort(ctx, hex_address, stake_id, pool, for_claim=True)

    tx = {
        "type": "LIQUIDITY_CLAIM",
        "from": hex_address,
        "to": hex_address,
        "amount": 0,
        "fee": fee_seconds,
        "payload": {
            "pool_id": stake_pool,
            "stake_id": stake_id,
            "to": hex_address,
            "amount": 0,
        },
    }

    try:
        tx_hash = _submit_liquidity_transaction(ctx, wallet_data, tx)
    except click.Abort:
        raise
    except click.ClickException as e:
        error(str(e))
        ctx.exit(1)
        return
    except _LIQUIDITY_TX_ERRORS as e:
        detail = _http_error_detail(e)
        error(f"Error submitting liquidity claim: {detail or e}")
        ctx.exit(1)
        return

    success(f"Submitted liquidity claim for stake {stake_id} (tx={tx_hash})")
    output(
        {"transaction_hash": tx_hash, "stake_id": stake_id, "fee": str(fee)},
        ctx.obj.get("output_format", "table"),
    )


@wallet.command(
    name="liquidity-unstake",
    epilog="""Examples:

  aitbc wallet liquidity-unstake --stake-id lstake-5678 --pool main
  aitbc wallet liquidity-unstake --stake-id lstake-5678 --retry-rejected""",
)
@click.option("--stake-id", "stake_id", required=True, help="Stake ID.")
@click.option("--pool", default="main", help="Liquidity pool name (must match the stake's pool)")
@click.option(
    "--retry-rejected",
    is_flag=True,
    help="Use a fresh signed attempt ID after confirming the prior withdrawal was rejected.",
)
@click.option("--fee", type=DECIMAL, default=DEFAULT_TX_FEE_AIT, help="Transaction fee in AIT")
@ALLOW_HIGH_FEE_OPTION
@click.pass_context
@wallet_password_options
@wallet_override_options
def liquidity_unstake(
    ctx,
    stake_id: str,
    pool: str,
    retry_rejected: bool,
    fee: Decimal,
    allow_high_fee: bool,
    password: str | None,
    password_file: str | None,
    password_stdin: bool,
    wallet_name_override: str | None,
    wallet_path_override: str | None,
    rpc_url_override: str | None,
    chain_id_override: str | None,
):
    """Withdraw a liquidity stake and its accumulated rewards."""
    validate_tx_fee(ctx, fee, allow_high_fee=allow_high_fee)
    _rebind_wallet_overrides(ctx, wallet_name_override, wallet_path_override, rpc_url_override, chain_id_override)
    wallet_name = ctx.obj["wallet_name"]
    # liquidity_unstake re-saves the wallet file — configured-dir resolution only (CLI-6c).
    wallet_path = ctx.obj.get("wallet_path")
    if not wallet_path or not Path(wallet_path).exists():
        abort(
            ctx,
            wallet_write_restricted_message(find_wallet_file_report(wallet_name)),
            error_type=NotFoundError,
        )

    resolved_password = resolve_wallet_password(
        wallet_name,
        password=password,
        password_file=password_file,
        password_stdin=password_stdin,
        allow_unencrypted=True,
        wallet_path=Path(wallet_path) if str(wallet_path) else None,
        ctx=ctx,
    )
    wallet_data = _load_wallet(Path(wallet_path), wallet_name, password=resolved_password)
    hex_address = canonical_address(wallet_data["address"])
    fee_seconds = int(ait_to_units(fee))

    # #2734/#2739: record the withdrawing principal and the stake's own
    # pool_id; payload.amount must always be present — omitting it lets the
    # node inject amount into the signed payload, which invalidates the
    # signature (403 "Invalid transaction signature").
    stake_pool, stake_amount = _liquidity_stake_or_abort(ctx, hex_address, stake_id, pool, for_withdraw=True)

    tx: dict[str, Any] = {
        "type": "LIQUIDITY_WITHDRAW",
        "from": hex_address,
        "to": hex_address,
        "amount": 0,
        "fee": fee_seconds,
        "payload": {
            "pool_id": stake_pool,
            "stake_id": stake_id,
            "to": hex_address,
            "amount": stake_amount,
        },
    }
    if retry_rejected:
        # #2745: a fresh attempt id makes the retry a distinct signed
        # transaction — the deterministic hash of the rejected original can
        # never collide with it, and the nonce view proves the slot is free.
        tx["payload"]["attempt_id"] = uuid4().hex

    try:
        tx_hash = _submit_liquidity_transaction(ctx, wallet_data, tx)
    except click.Abort:
        raise
    except click.ClickException as e:
        error(str(e))
        ctx.exit(1)
        return
    except _LIQUIDITY_TX_ERRORS as e:
        detail = _http_error_detail(e)
        error(f"Error submitting liquidity withdraw: {detail or e}")
        ctx.exit(1)
        return

    for rec in wallet_data.get("liquidity", []):
        if rec.get("stake_id") == stake_id and rec.get("status") == "active":
            rec["status"] = "completed"
    _resave_wallet(ctx, Path(wallet_path), wallet_data, resolved_password)

    success(f"Submitted liquidity unstake for stake {stake_id} (tx={tx_hash})")
    output(
        {"transaction_hash": tx_hash, "stake_id": stake_id, "fee": str(fee)},
        ctx.obj.get("output_format", "table"),
    )


def _pool_main_address() -> str:
    """Return the canonical pool main address deterministically."""
    from aitbc.crypto.signature_recovery import canonical_address
    from eth_utils import keccak

    return canonical_address("0x" + keccak(b"aitbc.pool.main").hex()[:40])
