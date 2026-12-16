"""Signed orders on the hub exchange — ETH-11 phase 2 (design: eth8-exchange-page).

Command tree:

    aitbc exchange order place  --side BUY|SELL --amount AIT --price ETH/AIT
    aitbc exchange order cancel <order_id>
    aitbc exchange order fund   <order_id> [--print]
    aitbc exchange order my     [--address 0x… | --wallet name]
    aitbc exchange node register [--label NAME]
    aitbc exchange node set-payout --eth-address 0x…
    aitbc exchange node list

Wallet sovereignty (design sovereignty check, decided 14 Oct): every command
that produces a signature calls ``load_wallet_for_payment`` — the node's own
local keystore on this host. No code path here reads, requests, or signs with
another node's key, password, mnemonic, or keystore, and none needs SSH
between nodes. The hub verifies signatures; keys never leave the node.

Envelope shapes must match
``apps/exchange/simple_exchange/handlers/exchange.py`` exactly — the exchange
verifies ``keccak256(canonical JSON)`` over the pinned field set.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, NoReturn, cast

import click

from aitbc.utils.units import DEFAULT_TX_FEE_AIT

from ...utils import DECIMAL, info, output, resolve_output_format, success
from ...utils.address import to_canonical
from ...utils.error_handling import abort
from ...utils.fee_guard import ALLOW_HIGH_FEE_OPTION, validate_tx_fee
from ...utils.http_client import (
    AITBCHTTPClient,
    NetworkError,
    http_error_detail,
    http_response_status,
    server_answered_status,
)
from ...utils.chain_id import resolve_chain_id
from ...utils.island_credentials import get_chain_id as get_island_chain_id
from ...utils.island_credentials import get_rpc_endpoint
from ...utils.wallet_loader import _resolve_wallet_name_and_path, load_wallet_for_payment
from ...utils.wallet_paths import find_wallet_file, is_service_wallet_path
from ...utils.wallet_secret import resolve_wallet_password, wallet_password_options
from ..transactions import _send_transaction_impl

TICKS_PER_UNIT = 100_000_000  # 8 decimal places — mirrors db.py
PAIR = "AIT/ETH"
_ORDER_ACTION = "exchange_cancel"
_REGISTER_ACTION = "exchange_register"
_PAYOUT_ACTION = "exchange_set_payout"
DEFAULT_EXPIRES_IN = 1440  # blocks (~4 h at 10 s/block)


def _to_ticks(ctx, value: Decimal, what: str) -> int:
    """Exact Decimal -> integer ticks; refuses anything not representable."""
    try:
        ticks = value * TICKS_PER_UNIT
    except (InvalidOperation, ValueError) as e:
        abort(ctx, f"Invalid {what}: {value}", from_exception=e)
        return 0
    if ticks != ticks.to_integral_value():
        abort(ctx, f"{what} {value} exceeds 8-decimal precision")
        return 0
    return int(ticks)


def _exchange_base_url(ctx, override: str | None) -> str:
    """The exchange service base URL — refuses the blockchain-RPC fallback."""
    from ...config import get_config

    base = (override or get_config().exchange_service_url or "").rstrip("/")
    if not base:
        abort(ctx, "Exchange URL unresolved — set exchange_service_url or HUB_EXCHANGE_URL")
    elif base.endswith("/rpc"):
        abort(
            ctx,
            "exchange_service_url resolved to the blockchain RPC — set HUB_EXCHANGE_URL "
            "(or aitbc config set exchange_service_url …) to the exchange service base",
        )
    return base


def _exchange_client(ctx, override: str | None) -> AITBCHTTPClient:
    return AITBCHTTPClient(base_url=_exchange_base_url(ctx, override), timeout=15)


def _exchange_unreachable(ctx, client: AITBCHTTPClient, e: NetworkError) -> None:
    """Abort naming the resolved exchange URL.

    ``Cannot reach exchange: Not found`` alone reads as an outage when the
    real cause is a defaulted/mis-mounted URL (aitbc#4680): with no
    ``HUB_EXCHANGE_URL`` the config resolves to the bare hub origin, where a
    hub nginx without the OPS-4 ``/api/*`` exchange mount answers 404.
    """
    detail = http_error_detail(e) or str(e)
    hint = ""
    status = http_response_status(e) or server_answered_status(e)
    if status == 404:
        hint = (
            f" — {client.base_url} answered 404; the exchange API is likely not "
            "mounted at that base. Set HUB_EXCHANGE_URL (or "
            "exchange_service_url) to the exchange service, e.g. "
            "http://127.0.0.1:8106"
        )
    abort(ctx, f"Cannot reach exchange at {client.base_url}: {detail}{hint}", from_exception=e)


def _get_orderbook(client: AITBCHTTPClient) -> dict[str, Any]:
    """Fetch the order book, falling back to the public nginx alias on 401.

    ``exchange_service_url`` resolves to the bare hub origin on followers
    (``aitbc/config/hub.py: hub_exchange_url``); there ``GET
    /api/orders/orderbook`` falls into nginx's generic ``/api/`` mount →
    api-gateway → 401, while the public read alias ``/exchange-api/orderbook``
    proxies the exchange service directly (#3967). A direct service base
    (``:8106``) serves the canonical path and has no alias, so the fallback
    only fires on the 401.
    """
    try:
        return client.get("/api/orders/orderbook")
    except NetworkError as e:
        status = http_response_status(e) or server_answered_status(e)
        if status != 401:
            raise
        return client.get("/exchange-api/orderbook")


def _get_recent_trades(client: AITBCHTTPClient, limit: int) -> list[dict[str, Any]]:
    """Fetch the public trades tape, with the same 401 alias fallback as
    ``_get_orderbook`` — ``/exchange-api/trades`` proxies
    ``/api/trades/recent`` on the hub nginx (its ``proxy_pass`` carries no
    ``?``, so ``?limit=`` survives the alias)."""
    try:
        # /api/trades/recent answers a bare JSON array — client.get is typed
        # for object endpoints, so the list shape is asserted here.
        return cast("list[dict[str, Any]]", client.get("/api/trades/recent", params={"limit": limit}))
    except NetworkError as e:
        status = http_response_status(e) or server_answered_status(e)
        if status != 401:
            raise
        return cast("list[dict[str, Any]]", client.get("/exchange-api/trades", params={"limit": limit}))


def _chain_head(ctx) -> int:
    """Local node's chain head — the same chain the hub exchange validates against."""
    client = AITBCHTTPClient(base_url=get_rpc_endpoint(), timeout=10)
    try:
        head = client.get("/head")
    except NetworkError as e:
        status = server_answered_status(e)
        if status is not None:
            abort(
                ctx, f"Local blockchain RPC refused the request (HTTP {status}): {http_error_detail(e) or e}", from_exception=e
            )
        abort(ctx, f"Cannot reach local blockchain RPC for chain head: {e}", from_exception=e)
        return 0
    height = head.get("height") if isinstance(head, dict) else None
    if not isinstance(height, int):
        abort(ctx, "Local blockchain RPC returned no chain height")
        return 0
    return height


def _envelope_chain_id(ctx, override: str | None) -> str:
    """The envelope chain_id: explicit flag, else resolved against this node's
    own RPC — fail-closed, never a silent default: a guessed chain_id signs an
    unverifiable envelope.

    ``resolve_chain_id`` keeps ``--chain-id``/``CHAIN_ID`` ahead of the probe;
    when no node answers the probe the island credentials' ``island_chain_id``
    (written and validated at join) is the last source before the abort — a
    wrong value there still fails closed at exchange signature verification.
    """
    if override:
        return override
    rpc_endpoint = get_rpc_endpoint()
    chain_id = resolve_chain_id(ctx, rpc_endpoint, required=False)
    if chain_id:
        return chain_id
    try:
        chain_id = get_island_chain_id()
    except (FileNotFoundError, PermissionError, ValueError):
        chain_id = ""
    if chain_id:
        return chain_id
    abort(
        ctx,
        f"Chain ID lookup via {rpc_endpoint} failed and island credentials carry no "
        "island_chain_id. Set CHAIN_ID or pass --chain-id",
    )
    raise AssertionError("unreachable: abort always raises")


def _node_state(client: AITBCHTTPClient, ctx, address: str) -> tuple[int, dict[str, Any]]:
    """Exchange-scoped nonce + the node's registry/orders row via my-orders."""
    try:
        info_doc = client.get("/api/exchange/my-orders", params={"addr": address})
    except NetworkError as e:
        _exchange_unreachable(ctx, client, e)
        return 0, {}
    nonce = info_doc.get("next_nonce", 0)
    return (nonce if isinstance(nonce, int) else 0), info_doc


def _sign_envelope(envelope: dict[str, Any], private_key: str) -> str:
    """keccak256(canonical JSON) + secp256k1 — the repo's canonical signing."""
    from aitbc.crypto.crypto import sign_transaction_data

    return sign_transaction_data(envelope, private_key)


def _post_signed(
    client: AITBCHTTPClient, ctx, path: str, envelope: dict[str, Any], signature: str, address: str
) -> dict[str, Any]:
    """POST a signed action; the signature doubles as the dedupe idempotency key."""
    try:
        return client.post(
            path,
            json={"envelope": envelope, "signature": signature, "user_address": address},
            idempotency_key=signature,
        )
    except NetworkError as e:
        status = http_response_status(e)
        detail = http_error_detail(e)
        if detail:
            abort(ctx, f"Exchange answered {status}: {detail}", from_exception=e)
        else:
            abort(ctx, f"Exchange request failed: {e}", from_exception=e)
        return {}


def _load_signer(ctx, wallet, password, password_file, password_stdin) -> tuple[str, str, str]:
    """This node's own wallet — (address, private_key, wallet_id)."""
    address, private_key, wallet_id = load_wallet_for_payment(
        ctx,
        wallet_name=wallet,
        password=password,
        password_file=password_file,
        password_stdin=password_stdin,
        require_private_key=True,
    )
    if private_key is None:  # unreachable under require_private_key; narrows the type
        abort(ctx, "Wallet has no private key available for signing")
        raise AssertionError("unreachable: abort always raises")
    return address, private_key, wallet_id


@click.group(name="order")
def order():
    """Signed AIT/ETH orders on the hub exchange — funded under
    EXCHANGE_SETTLEMENT_ENABLED (flag-off: unfunded, settlement-free)."""


@click.group(name="node")
def node():
    """Node registration on the hub exchange."""


def _funding_hint(result: dict[str, Any]) -> None:
    """Render the funding instruction attached to an unfunded order
    (EXCHANGE_SETTLEMENT_ENABLED on the hub). Flag-off responses carry no
    'funding' key — nothing is printed, byte-identical to before."""
    funding = result.get("funding")
    if not isinstance(funding, dict) or funding.get("state") != "unfunded":
        return
    if funding.get("type") == "eth_prepay":
        info(
            f"To fund: send {funding.get('needed_eth')} ETH (Sepolia) to "
            f"{funding.get('bridge_eth_address')} with the input-data tag "
            f"'{funding.get('tag')}' — the deposit monitor records it "
            "exchange_prepay and the settlement monitor credits your "
            "prepaid balance. Send from an EOA directly: contract wallets, "
            "account-abstraction and batch senders are invisible to the "
            "deposit watcher (#3702)."
        )
    elif funding.get("type") == "ait_lock":
        payload = funding.get("payload") or f"sell_quote={result.get('id')}"
        info(
            f"To fund: send a TRANSFER of at least {funding.get('required_ait')} "
            f"AIT to {funding.get('escrow')} with payload '{payload}' from "
            "this wallet — stranger locks are refunded, never credited."
        )


@order.command(
    "place",
    epilog="""Examples:

  aitbc exchange order place --side SELL --amount 10 --price 0.000083 --wallet node2

  aitbc exchange order place --side BUY --amount 5 --price 0.000083 \\
      --expires-in 720 --wallet node2 --password-stdin""",
)
@click.option("--side", type=click.Choice(["BUY", "SELL"]), required=True, help="Order side")
@click.option("--amount", "amount", type=DECIMAL, required=True, help="AIT amount (8-decimal exact)")
@click.option("--price", "price", type=DECIMAL, required=True, help="ETH price per AIT (within the oracle band)")
@click.option(
    "--expires-in",
    type=int,
    default=DEFAULT_EXPIRES_IN,
    show_default=True,
    help="Blocks until the order envelope expires",
)
@click.option("--wallet", default=None, help="Wallet name or file path (this node's own wallet)")
@wallet_password_options
@click.option("--chain-id", default=None, help="Envelope chain_id (default: island credentials)")
@click.option("--exchange-url", default=None, help="Override exchange service base URL")
@click.pass_context
def order_place(ctx, side, amount, price, expires_in, wallet, password, password_file, password_stdin, chain_id, exchange_url):
    """Sign and place an AIT/ETH order. Under settlement the response
    carries the funding instruction — rendered as a hint above the JSON."""
    if amount <= 0 or price <= 0:
        abort(ctx, "amount and price must be positive")
    address, private_key, _wallet_id = _load_signer(ctx, wallet, password, password_file, password_stdin)
    client = _exchange_client(ctx, exchange_url)
    nonce, info_doc = _node_state(client, ctx, address)
    if not info_doc.get("registered"):
        abort(ctx, f"{address} is not a registered exchange node — run 'aitbc exchange node register' first")
    envelope = {
        "side": side,
        "pair": PAIR,
        "amount_ticks": _to_ticks(ctx, amount, "amount"),
        "price_ticks": _to_ticks(ctx, price, "price"),
        "expiry_height": _chain_head(ctx) + expires_in,
        "account_nonce": nonce,
        "chain_id": _envelope_chain_id(ctx, chain_id),
    }
    signature = _sign_envelope(envelope, private_key)
    result = _post_signed(client, ctx, "/api/orders", envelope, signature, address)
    success(f"Order placed: {side} {amount} AIT @ {price} ETH (id {result.get('id')}, status {result.get('status')})")
    _funding_hint(result)
    output(result, resolve_output_format(ctx))


@order.command(
    "cancel",
    epilog="""Example:

  aitbc exchange order cancel 42 --wallet node2""",
)
@click.argument("order_id", type=int)
@click.option(
    "--expires-in",
    type=int,
    default=120,
    show_default=True,
    help="Blocks until the cancel envelope expires",
)
@click.option("--wallet", default=None, help="Wallet name or file path — must be the order owner's")
@wallet_password_options
@click.option("--chain-id", default=None, help="Envelope chain_id (default: island credentials)")
@click.option("--exchange-url", default=None, help="Override exchange service base URL")
@click.pass_context
def order_cancel(ctx, order_id, expires_in, wallet, password, password_file, password_stdin, chain_id, exchange_url):
    """Sign and submit a cancel for one of this node's own orders."""
    address, private_key, _wallet_id = _load_signer(ctx, wallet, password, password_file, password_stdin)
    client = _exchange_client(ctx, exchange_url)
    nonce, _info_doc = _node_state(client, ctx, address)
    envelope = {
        "action": _ORDER_ACTION,
        "order_id": order_id,
        "expiry_height": _chain_head(ctx) + expires_in,
        "account_nonce": nonce,
        "chain_id": _envelope_chain_id(ctx, chain_id),
    }
    signature = _sign_envelope(envelope, private_key)
    result = _post_signed(client, ctx, f"/api/orders/{order_id}/cancel", envelope, signature, address)
    success(f"Order {order_id}: {result.get('status')}")
    output(result, resolve_output_format(ctx))


@order.command(
    "my",
    epilog="""Examples:

  aitbc exchange order my --wallet node2
  aitbc exchange order my --address 0xF1C8…""",
)
@click.option("--wallet", default=None, help="Wallet name (address only — no signing)")
@click.option("--address", "address_opt", default=None, help="Plain 0x address (no wallet needed)")
@click.option("--exchange-url", default=None, help="Override exchange service base URL")
@click.pass_context
def order_my(ctx, wallet, address_opt, exchange_url):
    """Show this node's orders and next exchange nonce (read-only)."""
    if address_opt:
        address = address_opt
    elif wallet:
        address, _wid, _wpath = _fund_wallet_address(ctx, wallet)
    else:
        abort(ctx, "Provide --wallet or --address")
        return
    client = _exchange_client(ctx, exchange_url)
    nonce, info_doc = _node_state(client, ctx, address)
    output(
        {
            "address": info_doc.get("address"),
            "label": info_doc.get("label"),
            "registered": info_doc.get("registered"),
            "next_nonce": nonce,
            "orders": info_doc.get("orders") or [],
        },
        resolve_output_format(ctx),
        title="My exchange orders",
    )


@order.command(
    "book",
    epilog="""Examples:

  aitbc exchange order book

  aitbc exchange order book --exchange-url http://10.0.0.1:8106""",
)
@click.option("--exchange-url", default=None, help="Override exchange service base URL")
@click.pass_context
def order_book(ctx, exchange_url):
    """Show the hub exchange's open order book (read-only).

    Unlike ``order my`` this needs no wallet or address — the book is a
    public read of open BUY/SELL orders on the exchange service.
    """
    client = _exchange_client(ctx, exchange_url)
    try:
        book = _get_orderbook(client)
    except NetworkError as e:
        _exchange_unreachable(ctx, client, e)
        return
    output(book, resolve_output_format(ctx), title="Exchange order book")


@click.command(
    "trades",
    epilog="""Examples:

  aitbc exchange trades

  aitbc exchange trades --limit 50 --exchange-url http://10.0.0.1:8106""",
)
@click.option("--limit", type=int, default=20, help="Max tape rows (server clamps to 1-500)")
@click.option("--exchange-url", default=None, help="Override exchange service base URL")
@click.pass_context
def trades(ctx, limit, exchange_url):
    """Show the hub exchange's recent trades tape (read-only).

    Public read of matched orders — ``GET /api/trades/recent`` — the same
    surface scenario verifies use with curl. No wallet or address needed.
    """
    client = _exchange_client(ctx, exchange_url)
    try:
        tape = _get_recent_trades(client, limit)
    except NetworkError as e:
        _exchange_unreachable(ctx, client, e)
        return
    output({"trades": tape}, resolve_output_format(ctx), title="Exchange trades")


def _fund_wallet_address(ctx, wallet: str | None) -> tuple[str, str, Path | None]:
    """(address, wallet_id, wallet_path) for ``order fund`` — resolved
    without touching key material.

    ``load_wallet_for_payment`` cannot serve this call: for an encrypted
    file wallet it resolves a signing password and decrypts eagerly, so even
    ``order fund --print`` died with "No wallet password available" before
    the funding block was read (CLI-4 — the 15 Oct D1 live find). An
    encrypted wallet file keeps ``address`` in plaintext, so reading the
    field directly needs no secret; the daemon fallback needs no key either.
    The lock send re-reads the keystore itself inside
    ``_send_transaction_impl`` — the password is resolved once, right before
    the broadcast, so ``--password-stdin`` is consumed exactly one time.
    """
    name, _resolved = _resolve_wallet_name_and_path(wallet_name=wallet)
    path = find_wallet_file(name)
    if path is None:
        # No file wallet — the daemon may still know it (same fallback the
        # payment loader uses).
        from ..config import get_config
        from ...utils.dual_mode_wallet_adapter import DualModeWalletAdapter

        info_doc = DualModeWalletAdapter(get_config(), use_daemon=True).get_wallet_info(name)
        if not info_doc:
            abort(ctx, f"Wallet '{name}' not found")
            raise AssertionError("unreachable: abort always raises")
        address = to_canonical(info_doc.get("address", ""))
        if not address:
            abort(ctx, f"Wallet '{name}' has no address")
            raise AssertionError("unreachable: abort always raises")
        return address, name, None
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError) as e:
        abort(ctx, f"Cannot read wallet '{name}': {e}", from_exception=e)
        raise AssertionError("unreachable: abort always raises") from e
    metadata = data.get("metadata") or {}
    raw = data.get("address") or metadata.get("address") or metadata.get("original_address")
    if not raw:
        abort(ctx, f"Wallet '{name}' has no address")
        raise AssertionError("unreachable: abort always raises")
    return to_canonical(str(raw)), name, path


def _print_fund_equivalent(send_line: str, wallet_path: Path | None) -> None:
    """--print output for order fund: the resolved wallet file (when the
    shared search picked it from the service dir) plus the equivalent raw
    'transactions send' line — nothing is broadcast."""
    if wallet_path is not None and is_service_wallet_path(Path(wallet_path)):
        info(f"Using wallet file: {wallet_path}")
    info("Not broadcasting — equivalent raw command:")
    click.echo(send_line)


@order.command(
    "fund",
    epilog="""Examples:

  aitbc exchange order fund 42 --wallet node2 --password-stdin
  aitbc exchange order fund 42 --wallet node2 --print""",
)
@click.argument("order_id", type=int)
@click.option(
    "--fee",
    type=DECIMAL,
    default=DEFAULT_TX_FEE_AIT,
    show_default=True,
    help="AIT chain fee for the lock transfer (standard chain fee)",
)
@ALLOW_HIGH_FEE_OPTION
@click.option("--print", "print_only", is_flag=True, help="Emit the equivalent 'transactions send' line; broadcast nothing")
@click.option("--wallet", default=None, help="Wallet name (not a file path) — must be the order owner's")
@wallet_password_options
@click.option("--rpc-url", default=None, help="Blockchain RPC URL for the lock transfer")
@click.option("--exchange-url", default=None, help="Override exchange service base URL")
@click.pass_context
def order_fund(
    ctx, order_id, fee, allow_high_fee, print_only, wallet, password, password_file, password_stdin, rpc_url, exchange_url
):
    """Fund an unfunded SELL order with its AIT escrow lock.

    Reads the funding instruction from my-orders (escrow address, required
    AIT, sell_quote payload) and sends the lock TRANSFER from this node's
    own wallet — the sender must be the order owner (stranger locks are
    refunded, never credited). --print emits the equivalent
    'transactions send' line without broadcasting anything.

    Operator note (CLI-1/CLI-4): the password path was fixed after the
    15 Oct D1 find — the loader's resolution is replaced by a plaintext
    address read plus a single password resolution reused for the send,
    covered by a real encrypted-wallet test. The command has still never
    broadcast live — a real transfer is an AIT move the operator names
    explicitly.
    """
    validate_tx_fee(ctx, fee, allow_high_fee=allow_high_fee)
    address, wallet_id, wallet_path = _fund_wallet_address(ctx, wallet)
    client = _exchange_client(ctx, exchange_url)
    _nonce, doc = _node_state(client, ctx, address)
    row = next((o for o in (doc.get("orders") or []) if o.get("id") == order_id), None)
    if row is None:
        abort(ctx, f"Order {order_id} is not among {address}'s orders")
        return
    if row.get("order_type") != "SELL":
        abort(
            ctx, f"Order {order_id} is a BUY — fund it with an ETH prepay tagged EXCHANGE_DEPOSIT:{address}, not an AIT lock"
        )
        return
    funding = row.get("funding")
    if row.get("status") != "open" or row.get("funded_state") != "unfunded" or not isinstance(funding, dict):
        abort(
            ctx,
            f"Order {order_id} is not awaiting a lock (status={row.get('status')}, funded_state={row.get('funded_state')})",
        )
        return
    if funding.get("type") != "ait_lock":
        abort(ctx, f"Order {order_id} expects {funding.get('type')} funding, not an AIT lock")
        return
    escrow = funding.get("escrow") or ""
    if not escrow:
        abort(ctx, "Funding block carries no escrow address — AIT_SELL_ESCROW unset on the exchange")
        return
    try:
        required = Decimal(str(funding.get("required_ait") or "0"))
    except InvalidOperation as e:
        abort(ctx, f"Unparseable required_ait in funding block: {funding.get('required_ait')!r}", from_exception=e)
        return
    if required <= 0:
        abort(ctx, f"Unparseable required_ait in funding block: {funding.get('required_ait')!r}")
        return
    send_line = (
        f"aitbc transactions send --from {wallet_id} --to {escrow} "
        f"--amount {required} --fee {fee} --payload '{{\"sell_quote\": {order_id}}}'"
    )
    if print_only:
        _print_fund_equivalent(send_line, wallet_path)
        return
    pw = resolve_wallet_password(
        wallet_id,
        password=password,
        password_file=password_file,
        password_stdin=password_stdin,
        allow_unencrypted=True,
        wallet_path=wallet_path,
        ctx=ctx,
    )
    tx_hash = _send_transaction_impl(wallet_id, escrow, required, fee, pw, rpc_url=rpc_url, payload={"sell_quote": order_id})
    if not tx_hash:
        abort(ctx, f"Lock transfer for order {order_id} failed — see the error above")
        return
    success(f"Lock sent for order {order_id}: {tx_hash} — the settlement monitor funds it once it lands")
    output(
        {"order_id": order_id, "ait_tx_hash": tx_hash, "escrow": escrow, "required_ait": str(required)},
        resolve_output_format(ctx),
    )


@node.command(
    "register",
    epilog="""Example:

  aitbc exchange node register --wallet node2

The label is pinned by the exchange's registry seed; --label must match it.""",
)
@click.option("--wallet", default=None, help="Wallet name or file path — the node's registered AIT wallet")
@click.option("--label", default=None, help="Registry label (must equal the seeded label; default: use seeded)")
@click.option(
    "--expires-in",
    type=int,
    default=DEFAULT_EXPIRES_IN,
    show_default=True,
    help="Blocks until the register envelope expires",
)
@wallet_password_options
@click.option("--chain-id", default=None, help="Envelope chain_id (default: island credentials)")
@click.option("--exchange-url", default=None, help="Override exchange service base URL")
@click.pass_context
def node_register(ctx, wallet, label, expires_in, password, password_file, password_stdin, chain_id, exchange_url):
    """Claim this node's seeded registry row with a signed envelope."""
    address, private_key, _wallet_id = _load_signer(ctx, wallet, password, password_file, password_stdin)
    client = _exchange_client(ctx, exchange_url)
    nonce, info_doc = _node_state(client, ctx, address)
    seeded_label = info_doc.get("label")
    if label is None:
        if not seeded_label:
            abort(ctx, "No seeded registry row for this address — the hub operator seeds labels")
            return
        label = seeded_label
    if info_doc.get("registered"):
        info(f"{address} is already registered as '{seeded_label}'")
        return
    envelope = {
        "action": _REGISTER_ACTION,
        "address": address,
        "label": label,
        "expiry_height": _chain_head(ctx) + expires_in,
        "account_nonce": nonce,
        "chain_id": _envelope_chain_id(ctx, chain_id),
    }
    signature = _sign_envelope(envelope, private_key)
    result = _post_signed(client, ctx, "/api/exchange/nodes/register", envelope, signature, address)
    success(f"Registered on the hub exchange as '{result.get('label')}'")
    output(result, resolve_output_format(ctx))


@node.command(
    "set-payout",
    epilog="""Example:

  aitbc exchange node set-payout --eth-address 0xAbc… --wallet node2 --password-stdin

The address is normalized to EIP-55 checksum form before signing; the
exchange refuses anything else. Applies to orders placed after the claim.""",
)
@click.option(
    "--eth-address", "eth_address", required=True, help="Sepolia ETH payout address (any case — checksummed before signing)"
)
@click.option("--wallet", default=None, help="Wallet name or file path — the node's registered AIT wallet")
@click.option(
    "--expires-in",
    type=int,
    default=DEFAULT_EXPIRES_IN,
    show_default=True,
    help="Blocks until the set-payout envelope expires",
)
@wallet_password_options
@click.option("--chain-id", default=None, help="Envelope chain_id (default: island credentials)")
@click.option("--exchange-url", default=None, help="Override exchange service base URL")
@click.pass_context
def node_set_payout(ctx, eth_address, wallet, expires_in, password, password_file, password_stdin, chain_id, exchange_url):
    """Claim this node's ETH payout address with a signed envelope
    (dark while EXCHANGE_SETTLEMENT_ENABLED is off — a flag-off exchange
    answers 404, which is surfaced as-is)."""
    from eth_utils import to_checksum_address

    try:
        checksummed = to_checksum_address(eth_address)
    except (ValueError, TypeError):
        # #2447: do not leak the web3/eth-utils internal ("when sending a str,
        # it must be a hex string") into the JSON error detail — report a
        # clean validation failure instead.
        abort(
            ctx,
            f"Invalid --eth-address: {eth_address!r} (expected 0x followed by 40 hex chars)",
            from_exception=ValueError("invalid hex address"),
        )
        return
    address, private_key, _wallet_id = _load_signer(ctx, wallet, password, password_file, password_stdin)
    client = _exchange_client(ctx, exchange_url)
    nonce, _info_doc = _node_state(client, ctx, address)
    envelope = {
        "action": _PAYOUT_ACTION,
        "eth_address": checksummed,
        "expiry_height": _chain_head(ctx) + expires_in,
        "account_nonce": nonce,
        "chain_id": _envelope_chain_id(ctx, chain_id),
    }
    signature = _sign_envelope(envelope, private_key)
    result = _post_signed(client, ctx, "/api/exchange/nodes/payout", envelope, signature, address)
    success(f"Payout address set: {result.get('eth_address')} (previous: {result.get('previous_eth_address') or 'unset'})")
    output(result, resolve_output_format(ctx))


@node.command("list")
@click.option("--exchange-url", default=None, help="Override exchange service base URL")
@click.pass_context
def node_list(ctx, exchange_url):
    """List exchange nodes — the participants board (read-only, no wallet)."""
    client = _exchange_client(ctx, exchange_url)
    try:
        doc = client.get("/api/exchange/nodes")
    except NetworkError as e:
        _exchange_unreachable(ctx, client, e)
        return
    rows = doc.get("nodes") or []
    fmt = resolve_output_format(ctx)
    if fmt not in ("json", "yaml", "csv"):
        # #2439: machine formats get full values; tables truncate for display.
        rows = [
            {
                **r,
                **{
                    k: (v[:6] + "…" + v[-4:] if isinstance(v, str) and len(v) > 12 else v)
                    for k, v in r.items()
                    if k in ("address", "eth_address")
                },
            }
            for r in rows
            if isinstance(r, dict)
        ]
    output({"nodes": rows}, fmt, title="Exchange nodes")


def _abort_verify(message: str) -> NoReturn:
    raise click.ClickException(message)


def _verify_script_path() -> Path:
    """Locate scripts/exchange/exchange_verify.py relative to this CLI's repo checkout."""
    repo_root = next(
        (p for p in Path(__file__).resolve().parents if (p / "scripts/exchange/exchange_verify.py").is_file()), None
    )
    if repo_root is None:
        _abort_verify("exchange_verify.py not found relative to this CLI's repo checkout")
    return repo_root / "scripts" / "exchange" / "exchange_verify.py"


_VERIFY_DB_ALLOWED_PREFIX = "/var/lib/aitbc/"


def _existing_plain_file(value: str, flag: str) -> Path:
    """Validate a verifier DB path: absolute, under /var/lib/aitbc/, existing regular file, no '..' or symlinks."""
    p = Path(value)
    if not p.is_absolute():
        _abort_verify(f"{flag} must be an absolute path: {value}")
    if ".." in p.parts:
        _abort_verify(f"{flag} must not contain '..': {value}")
    try:
        resolved = p.resolve(strict=True)
    except OSError as e:
        _abort_verify(f"{flag}: cannot read {value}: {e}")
    if resolved != p:
        _abort_verify(f"{flag} must not be a symlink: {value}")
    if not p.is_file():
        _abort_verify(f"{flag} is not a regular file: {value}")
    if not str(p).startswith(_VERIFY_DB_ALLOWED_PREFIX):
        _abort_verify(f"{flag} must be under {_VERIFY_DB_ALLOWED_PREFIX.rstrip('/')}: {value}")
    return p


def _verify_argv(db, bridge_db, rpc_url, ait_rpc, escrow_address, bridge_address, as_json, settlement) -> list[str]:
    """Build the verifier argv — only the script's documented flags."""
    argv = [sys.executable]
    if db is not None:
        argv += ["--db", str(_existing_plain_file(db, "--db"))]
    # --db omitted on purpose: the script then resolves the service default
    # (EXCHANGE_DATABASE_URL / AITBC_DATA_DIR exchange.db) read-only itself.
    if bridge_db is not None:
        argv += ["--bridge-db", str(_existing_plain_file(bridge_db, "--bridge-db"))]
    for flag, value in (
        ("--rpc-url", rpc_url),
        ("--ait-rpc", ait_rpc),
        ("--escrow-address", escrow_address),
        ("--bridge-address", bridge_address),
    ):
        if value is not None:
            argv += [flag, value]
    if settlement:
        argv.append("--settlement")
    if as_json:
        argv.append("--json")
    if rpc_url is None and ait_rpc is None:
        argv.append("--no-chain")
    # The script path resolves last: an argument error must report itself,
    # not be masked by "exchange_verify.py not found" on a partial checkout.
    argv.insert(1, str(_verify_script_path()))
    return argv


@click.command(
    name="verify",
    epilog="""Examples:

  aitbc exchange verify --db /var/lib/aitbc/data/exchange/exchange.db

  aitbc exchange verify --db /var/lib/aitbc/data/exchange/exchange.db --bridge-db /var/lib/aitbc/data/bridge_deposits.db

  aitbc exchange verify --db ... --rpc-url https://sepolia.example --json""",
)
@click.option(
    "--db",
    default=None,
    help="Exchange SQLite DB path under /var/lib/aitbc/ (absolute, existing regular file, no symlinks). "
    "Default: the service path the script resolves (EXCHANGE_DATABASE_URL / AITBC_DATA_DIR exchange.db)",
)
@click.option(
    "--bridge-db",
    default=lambda: (os.environ.get("BRIDGE_DEPOSITS_DB") or "").strip() or None,
    help="bridge_deposits.db path under /var/lib/aitbc/ — enables the prepay cross-check (default: BRIDGE_DEPOSITS_DB env var)",
)
@click.option("--rpc-url", default=None, help="Sepolia JSON-RPC endpoint — enables eth-chain checks")
@click.option("--ait-rpc", default=None, help="AITBC chain RPC base URL — enables AIT checks with --escrow-address")
@click.option("--escrow-address", default=None, help="Sell-escrow account address for AIT checks")
@click.option("--bridge-address", default=None, help="Expected deposit destination (enforces `to` on prepays)")
@click.option(
    "--settlement",
    is_flag=True,
    help="Declare EXCHANGE_SETTLEMENT_ENABLED on for this DB — a registered node with orders but no eth_address is then a FAIL",
)
@click.option("--json", "as_json", is_flag=True, help="Machine-readable output")
@click.pass_context
def verify(ctx, db, bridge_db, rpc_url, ait_rpc, escrow_address, bridge_address, settlement, as_json):
    """Read-only exchange-book verifier (scripts/exchange/exchange_verify.py).

    Re-derives the exchange DB's funding and settlement claims. Read-only by
    construction: DBs open ``mode=ro`` and ``--no-chain`` is passed unless an
    RPC endpoint is given explicitly. The script's output and exit code pass
    through unchanged (exit 1 when any check FAILs).
    """
    argv = _verify_argv(db, bridge_db, rpc_url, ait_rpc, escrow_address, bridge_address, as_json, settlement)

    try:
        result = subprocess.run(argv, capture_output=True, text=True, timeout=600)
    except subprocess.TimeoutExpired:
        _abort_verify("exchange_verify timed out after 600s")
    if result.stdout:
        click.echo(result.stdout, nl=False)
    if result.stderr:
        click.echo(result.stderr, nl=False, err=True)
    ctx.exit(result.returncode)
