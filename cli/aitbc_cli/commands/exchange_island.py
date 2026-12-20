"""
Exchange Island CLI Commands
Commands for trading AIT coin against ETH on the island exchange
"""

import hashlib
import json
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any, Protocol, cast

import click
import httpx

from aitbc.utils.units import DEFAULT_TX_FEE_UNITS

from aitbc.exceptions import AITBCError
from ..utils import DECIMAL, info, output, success, warning
from ..utils.wallet_secret import wallet_password_options
from ..utils.error_handling import abort
from ..utils.wallet_loader import load_wallet_for_payment

# Import shared modules
from ..utils.http_client import AITBCHTTPClient, NetworkError, get_logger
from ..utils.address import to_canonical
from ..utils.island_credentials import get_chain_id, get_island_id, get_rpc_endpoint, load_island_credentials

# Expected failure surface for the command handlers below: filesystem/JSON,
# data-shape, runtime, optional-dependency imports, HTTP-client errors and
# AITBCError. RuntimeError covers generic runtime failures. CLIError is
# deliberately NOT listed (#2438): abort() raises it after emitting the
# refusal, and re-wrapping it printed a second JSON document under
# --output json. BaseExceptions still propagate (#1864).
_OPS_ERRORS = (
    OSError,
    ValueError,
    KeyError,
    TypeError,
    AttributeError,
    RuntimeError,
    ImportError,
    AITBCError,
    httpx.HTTPError,
)

# Initialize logger
logger = get_logger(__name__)

# Module-level keystore path (patchable in tests)
KEYSTORE_PATH = "/var/lib/aitbc/keystore/validator_keys.json"

# get_rpc_endpoint() returns a base URL that already ends in /rpc -- both the
# island-credentials value ("{scheme}://{host}/rpc") and the blockchain_rpc_url
# fallback normalise that way. The blockchain RPC mounts every router under
# /rpc (and /v1), so appending another /rpc produces /rpc/rpc/... and 404/503s.
# Path constants below are therefore relative to the /rpc-mounted router root.
ACCOUNT_PATH = "/account"
TX_SUBMIT_PATH = "/transaction"
TX_QUERY_PATH = "/transactions"


def _transaction_rows(response: Any) -> list[dict[str, Any]]:
    """Normalise a /rpc/transactions response to a list of rows.

    The route is declared ``-> list[dict[str, Any]]`` and a live node returns a
    bare list, but a {"transactions": [...]} envelope is tolerated so a peer
    returning one does not crash the caller.
    """
    rows = response.get("transactions", []) if isinstance(response, dict) else response
    return cast(list[dict[str, Any]], rows or [])


def _row_is_sealed(row: dict[str, Any]) -> bool:
    """Only confirmed, block-sealed rows count in the read model (#2520).

    ``/rpc/transactions`` also returns apply-rejected rows — ``status`` of
    ``rejected``/``failed`` with ``block_height`` NULL. A rejected order
    must not read as live, and a rejected cancel must not cancel a live
    order.

    The check applies only to RPC envelope rows, which always carry
    ``tx_hash``/``type``/``block_height`` keys (``_tx_result_row`` emits
    them unconditionally). Payload-shaped rows — simulated fallback and
    legacy flat fixtures — have none of these keys and no tx status to
    check, so they pass through untouched.
    """
    if not ({"tx_hash", "type", "block_height"} & row.keys()):
        return True
    return row.get("status") == "confirmed" and row.get("block_height") is not None


def _row_sender(row: dict[str, Any]) -> str:
    """Tx-level sender of a transaction row, normalised for comparison.

    ``payload.user_id`` is self-declared and attacker-chosen; only the
    sealed transaction's ``sender`` binds a cancel to the wallet that
    signed it (#2501).
    """
    sender = row.get("sender")
    return str(sender).lower() if sender else ""


def _apply_cancels(rows: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], set[str]]:
    """Correlate cancel transactions to their orders in the read model.

    A sealed EXCHANGE ``{"action": "cancel", "order_id": ...}`` tx marks the
    order it names cancelled: every order row with that order_id flips to
    "cancelled". Idempotent — a second cancel for the same order is a no-op.
    Cancel rows themselves are dropped from the result: a cancel is a status
    update on its order_id, never an order row of its own (#2400 —
    zero-amount "orders" polluted order history). Returns (rows, cancelled
    order_ids).

    #2501: a cancel is honoured only when the cancel tx's sender is the
    order row's sender — order_ids are public, so without the binding any
    funded wallet could erase anyone's order from the book. A cancel whose
    sender cannot be established, or that matches no same-sender order,
    is ignored entirely (the cancel row is still dropped).

    #2511: every cancel row for an order_id is kept — checking only the
    newest let a later foreign cancel shadow the owner's earlier valid
    one and resurrect the order. An order is cancelled when ANY of its
    cancels carries the order row's sender.
    """
    cancels: dict[str, list[dict[str, Any]]] = {}
    originals: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        payload = row.get("payload") or row
        if not isinstance(payload, dict):
            continue
        oid = payload.get("order_id", "")
        if payload.get("action") == "cancel":
            cancels.setdefault(oid, []).append(row)
        elif oid:
            originals.setdefault(oid, []).append(row)
    cancelled_ids: set[str] = set()
    for oid, cancel_rows in cancels.items():
        cancel_senders = {_row_sender(c) for c in cancel_rows} - {""}
        if not cancel_senders:
            continue
        for orig_row in originals.get(oid, []):
            if _row_sender(orig_row) in cancel_senders:
                orig_payload = orig_row.get("payload") or orig_row
                orig_payload["status"] = "cancelled"
                cancelled_ids.add(oid)
    kept = [
        row
        for row in rows
        if not isinstance(row.get("payload") or row, dict) or (row.get("payload") or row).get("action") != "cancel"
    ]
    return kept, cancelled_ids


def _order_owner_address(row: dict[str, Any]) -> str:
    """Owner of an order row: the sealed tx ``sender`` (#2501), falling back
    to the self-declared ``payload.user_id`` for legacy rows without one."""
    sender = _row_sender(row)
    if sender:
        return sender
    payload = row.get("payload") or row
    user_id = payload.get("user_id") if isinstance(payload, dict) else None
    return str(user_id).lower() if user_id else ""


def _verify_cancel_ownership(
    http_client: AITBCHTTPClient,
    island_id: str,
    order_id: str,
    address: str,
) -> str | None:
    """None when ``address`` owns an open order ``order_id``; else the reason.

    #4906: a cancel signed by a non-owner still seals and confirms, but the
    read model honours only cancels whose tx sender matches the order row's
    sender (#2501) — the CLI used to pay the fee and print 'cancelled
    successfully' while the order stayed open.
    """
    params = {"transaction_type": "EXCHANGE", "island_id": island_id, "order_id": order_id}
    try:
        rows = _fetch_exchange_transactions(http_client, params)
    except NetworkError as e:
        return f"Could not verify ownership of order {order_id} ({e}) — refusing to submit a cancel the book would ignore"
    kept, _cancelled = _apply_cancels(rows)
    open_rows = []
    for row in kept:
        payload = row.get("payload") or row
        if not isinstance(payload, dict) or payload.get("order_id") != order_id:
            continue
        if payload.get("status") == "open":
            open_rows.append(row)
    if not open_rows:
        return f"Order {order_id} is not open (already filled or cancelled, or never existed) — nothing to cancel"
    owners = {_order_owner_address(r) for r in open_rows} - {""}
    if not owners:
        return f"Could not establish the owner of order {order_id} — refusing to submit an unverifiable cancel"
    signer = str(to_canonical(address)).lower()
    if signer not in owners:
        return f"Order {order_id} is owned by a different wallet ({sorted(owners)[0][:10]}…) — this wallet cannot cancel it"
    return None


SIMULATED_TIMESTAMP = "2026-01-01T00:00:00+00:00"


def _as_decimal(value: Any) -> Decimal:
    """Convert a stored order quantity or price to Decimal without using float()."""
    return Decimal(str(value))


def safe_load_credentials():
    """Load island credentials with graceful error handling"""
    try:
        return load_island_credentials()
    except FileNotFoundError as e:
        abort(None, f"Island credentials not found: {e}. Run 'aitbc node island join' to join an island first")
        return None


def _sign_exchange_tx(tx_data: dict[str, Any], private_key: str) -> str:
    """Sign an exchange transaction the same way the blockchain RPC verifies it."""
    from eth_keys import keys
    from eth_utils import keccak

    has_amount = "amount" in tx_data
    tx_without_sig = {k: v for k, v in tx_data.items() if k != "signature" and not (has_amount and k == "value")}
    message = json.dumps(tx_without_sig, sort_keys=True, separators=(",", ":")).encode()
    msg_hash = keccak(message)
    pk_hex = private_key.removeprefix("0x")
    pk = keys.PrivateKey(bytes.fromhex(pk_hex))
    sig = pk.sign_msg_hash(msg_hash)
    return sig.to_hex()


class _NonceProbeClient(Protocol):
    """Structural surface ``_pending_aware_nonce`` needs — satisfied by
    ``AITBCHTTPClient`` and test stubs alike."""

    base_url: str

    def get(self, *args: Any, **kwargs: Any) -> Any: ...


def _pending_aware_nonce(client: _NonceProbeClient, address: str, sealed_nonce: int, chain_id: str) -> int:
    """Advance the sealed nonce past the sender's pending mempool slots (#4907).

    ``/account`` reports the sealed nonce only — a just-submitted buy still
    sits in the mempool, so a back-to-back sell re-signs the occupied
    (sender, nonce) slot and the node refuses with "nonce slot … already
    occupied". The shared ``pending_nonce_floor`` probe reads the same
    node's rejection-aware nonce view. A failed probe falls back to the
    sealed nonce — the pre-#2395 behaviour — rather than blocking the
    send.
    """
    from ..utils.nonce import pending_nonce_floor

    base = getattr(client, "base_url", "") or ""
    mempool_path = "/mempool" if base.rstrip("/").endswith("/rpc") else "/rpc/mempool"
    floor = pending_nonce_floor(client, address, sealed_nonce, chain_id, mempool_path=mempool_path)
    return floor if floor is not None else sealed_nonce


def _build_exchange_tx(
    ctx,
    side: str,
    ait_amount: Decimal,
    quote_currency: str,
    price: Decimal | None,
    wallet_name: str | None,
    password: str | None,
    password_file: str | None = None,
    password_stdin: bool = False,
) -> tuple[dict[str, Any], str, AITBCHTTPClient] | None:
    """Build a signed EXCHANGE transaction, returning the tx dict and an HTTP client."""
    credentials = safe_load_credentials()
    if not credentials:
        return None
    rpc_endpoint = get_rpc_endpoint()
    chain_id = get_chain_id()
    island_id = get_island_id()

    address, private_key, _wallet_name = load_wallet_for_payment(
        ctx, wallet_name, password=password, password_file=password_file, password_stdin=password_stdin
    )
    if not private_key:
        abort(ctx, f"Wallet '{_wallet_name}' has no usable private key; use a file wallet with --wallet")
        return None

    http_client = AITBCHTTPClient(base_url=rpc_endpoint, timeout=10)
    account = http_client.get(f"{ACCOUNT_PATH}/{address}", params={"chain_id": chain_id})
    # #4406: a missing nonce must not become nonce 0 — the signed EXCHANGE tx
    # would collide on (sender, 0) or be refused by the chain.
    nonce = account.get("nonce") if isinstance(account, dict) else None
    if nonce is None:
        abort(ctx, f"Account lookup for {address} returned no nonce — refusing to sign at a guessed nonce")
        raise AssertionError("unreachable: abort always raises")
    nonce = _pending_aware_nonce(http_client, address, int(nonce), chain_id)

    pair = f"AIT/{quote_currency}"
    order_id = f"exchange_{side}_{datetime.now(UTC).strftime('%Y%m%d%H%M%S')}_{hashlib.sha256(f'{address}{ait_amount}{quote_currency}'.encode()).hexdigest()[:8]}"

    order_payload: dict[str, Any] = {
        "action": side,
        "order_id": order_id,
        "user_id": address,
        "pair": pair,
        "side": side,
        "amount": str(ait_amount),
        "to": address,
        "status": "open",
        "island_id": island_id,
        "chain_id": chain_id,
        "created_at": datetime.now(UTC).isoformat(),
    }
    if side == "buy" and price:
        order_payload["max_price"] = str(price)
    if side == "sell" and price:
        order_payload["min_price"] = str(price)

    tx_data: dict[str, Any] = {
        "from": address,
        "to": address,
        "amount": 0,
        "fee": DEFAULT_TX_FEE_UNITS,
        "nonce": nonce,
        "type": "EXCHANGE",
        "chain_id": chain_id,
        "payload": order_payload,
    }
    tx_data["signature"] = _sign_exchange_tx(tx_data, private_key)
    return tx_data, order_id, http_client


def _hash_float(parts, low: float = 0.0, high: float = 1.0, decimals: int = 8) -> float:
    content = ":".join(str(p) for p in parts)
    normalized = int(hashlib.md5(content.encode(), usedforsecurity=False).hexdigest()[:8], 16) / 0xFFFFFFFF
    return round(low + normalized * (high - low), decimals)


def _hash_int(parts, low: int, high: int) -> int:
    content = ":".join(str(p) for p in parts)
    normalized = int(hashlib.md5(content.encode(), usedforsecurity=False).hexdigest()[:8], 16) / 0xFFFFFFFF
    return int(low + normalized * (high - low))


def _base_price(pair: str) -> float:
    return _hash_float(("exchange", "base", pair), 0.00005, 0.001, 8)


def _simulated_orderbook_transactions(pair: str, limit: int) -> list[dict[str, Any]]:
    base = _base_price(pair)
    transactions = []
    for i in range(1, limit + 1):
        ask_seed = ("exchange", "orderbook", pair, "ask", str(i))
        ask_price = round(base * (1 + i * 0.005), 8)  # not-money: demo/simulation value, not a live amount
        ask_amount = _hash_float(
            ask_seed + ("amount",), 10.0, 1000.0, 4
        )  # not-money: demo/simulation value, not a live amount
        ask_hash = hashlib.md5(":".join(ask_seed).encode(), usedforsecurity=False).hexdigest()
        transactions.append(
            {
                "side": "sell",
                "min_price": ask_price,
                "max_price": None,
                "amount": ask_amount,
                "user_id": ask_hash[:32],
                "order_id": f"sim_ask_{i:04d}_{ask_hash[:8]}",
                "pair": pair,
                "status": "open",
                "created_at": SIMULATED_TIMESTAMP,
            }
        )

        bid_seed = ("exchange", "orderbook", pair, "bid", str(i))
        bid_price = round(base * (1 - i * 0.005), 8)  # not-money: demo/simulation value, not a live amount
        bid_amount = _hash_float(
            bid_seed + ("amount",), 10.0, 1000.0, 4
        )  # not-money: demo/simulation value, not a live amount
        bid_hash = hashlib.md5(":".join(bid_seed).encode(), usedforsecurity=False).hexdigest()
        transactions.append(
            {
                "side": "buy",
                "min_price": None,
                "max_price": bid_price,
                "amount": bid_amount,
                "user_id": bid_hash[:32],
                "order_id": f"sim_bid_{i:04d}_{bid_hash[:8]}",
                "pair": pair,
                "status": "open",
                "created_at": SIMULATED_TIMESTAMP,
            }
        )
    return transactions


def _simulated_orders_for_pair(pair: str, count: int) -> list[dict[str, Any]]:
    base = _base_price(pair)
    orders = []
    for i in range(1, count + 1):
        side = "sell" if i % 2 == 0 else "buy"
        seed = ("exchange", "rates", pair, side, str(i))
        price = round(
            base * (1 + (i * 0.005) * (1 if side == "sell" else -1)), 8
        )  # not-money: demo/simulation value, not a live amount
        order_hash = hashlib.md5(":".join(seed).encode(), usedforsecurity=False).hexdigest()
        order = {  # not-money: demo/simulation value, not a live amount
            "side": side,
            "amount": _hash_float(seed + ("amount",), 10.0, 1000.0, 4),
            "user_id": order_hash[:32],
            "order_id": f"sim_{side}_{i:04d}_{order_hash[:8]}",
            "pair": pair,
            "status": "open",
            "created_at": SIMULATED_TIMESTAMP,
        }
        if side == "sell":
            order["min_price"] = price  # not-money: demo/simulation value, not a live amount
            order["max_price"] = None
        else:
            order["min_price"] = None
            order["max_price"] = price  # not-money: demo/simulation value, not a live amount
        orders.append(order)
    return orders


def _simulated_order_list(user: str | None, status: str | None, pair: str | None, island_id: str) -> list[dict[str, Any]]:
    pairs = [pair] if pair else SUPPORTED_PAIRS
    orders = []
    for p in pairs:
        base = _base_price(p)
        for i in range(1, 6):
            side = "sell" if i % 2 == 0 else "buy"
            seed = ("exchange", "orders", user or "any", status or "any", p, str(i))
            price = round(
                base * (1 + (i * 0.005) * (1 if side == "sell" else -1)), 8
            )  # not-money: demo/simulation value, not a live amount
            order_hash = hashlib.md5(":".join(seed).encode(), usedforsecurity=False).hexdigest()
            order = {  # not-money: demo/simulation value, not a live amount
                "order_id": f"sim_{side}_{i:04d}_{order_hash[:8]}",
                "pair": p,
                "side": side,
                "amount": _hash_float(seed + ("amount",), 10.0, 500.0, 4),
                "status": status or "open",
                "user_id": user or order_hash[:32],
                "created_at": SIMULATED_TIMESTAMP,
            }
            if side == "sell":
                order["min_price"] = price  # not-money: demo/simulation value, not a live amount
            else:
                order["max_price"] = price  # not-money: demo/simulation value, not a live amount
            orders.append(order)
    return orders


# Supported trading pairs
SUPPORTED_PAIRS = ["AIT/ETH"]


@click.group(
    epilog="""Examples:

  aitbc exchange-island buy --ait-amount 100 --quote-currency ETH

  aitbc exchange-island orderbook --pair AIT/ETH"""
)
def exchange_island():
    """Trade AIT against ETH, view order books, list orders, and cancel orders on the island exchange."""
    pass


@exchange_island.command(
    epilog="""Examples:

  aitbc exchange-island buy --ait-amount 100 --quote-currency ETH

  aitbc exchange-island buy --ait-amount 100 --quote-currency ETH --max-price 0.001 --wallet wallet-1"""
)
@click.option("--ait-amount", "ait_amount", required=True, type=DECIMAL, help="The Ait amount.")
@click.option("--quote-currency", "quote_currency", required=True, type=click.Choice(["ETH"]), help="The Quote currency.")
@click.option("--max-price", type=DECIMAL, help="Maximum price to pay per AIT")
@click.option("--wallet", default=None, help="Wallet name or file path for signing")
@wallet_password_options
@click.pass_context
def buy(
    ctx,
    ait_amount: Decimal,
    quote_currency: str,
    max_price: Decimal | None,
    wallet: str | None,
    password: str | None,
    password_file: str | None,
    password_stdin: bool,
):
    """Buy AIT with a quote currency using an optional wallet and maximum price."""
    try:
        if ait_amount <= 0:
            abort(ctx, "AIT amount must be greater than 0")

        built = _build_exchange_tx(
            ctx,
            "buy",
            ait_amount,
            quote_currency,
            max_price,
            wallet,
            password,
            password_file=password_file,
            password_stdin=password_stdin,
        )
        if built is None:
            return
        tx_data, order_id, http_client = built

        try:
            response = http_client.post(TX_SUBMIT_PATH, json=tx_data)
            success("Buy order created successfully!")
            success(f"Order ID: {order_id}")
            success(f"Buying {ait_amount} AIT with {quote_currency}")

            if max_price:
                success(f"Max price: {max_price:.8f} {quote_currency}/AIT")

            order_info = {
                "Order ID": order_id,
                "Pair": tx_data["payload"]["pair"],
                "Side": "BUY",
                "Amount": f"{ait_amount} AIT",
                "Max Price": f"{max_price:.8f} {quote_currency}/AIT" if max_price else "Market",
                "Status": "open",
                "User": tx_data["from"][:16] + "...",
                "Island": tx_data["payload"]["island_id"][:16] + "...",
            }
            fmt = ctx.obj.get("output_format", "table")
            if fmt in ("json", "yaml"):
                # #2438: two output() calls under json/yaml emit two JSON
                # documents back to back — unparseable. One document instead.
                output({"order": order_info, "transaction": response}, fmt)
            else:
                output(order_info, fmt)
                output(response, fmt, title="Transaction")
        except NetworkError as e:
            abort(ctx, f"Network error submitting transaction: {e}", from_exception=e)
        except _OPS_ERRORS as e:
            abort(ctx, f"Error submitting transaction: {e}", from_exception=e)

    except _OPS_ERRORS as e:
        abort(ctx, f"Error creating buy order: {str(e)}", from_exception=e)


@exchange_island.command(
    epilog="""Examples:

  aitbc exchange-island sell --ait-amount 100 --quote-currency ETH

  aitbc exchange-island sell --ait-amount 100 --quote-currency ETH --min-price 0.001 --wallet wallet-1"""
)
@click.option("--ait-amount", "ait_amount", required=True, type=DECIMAL, help="The Ait amount.")
@click.option("--quote-currency", "quote_currency", required=True, type=click.Choice(["ETH"]), help="The Quote currency.")
@click.option("--min-price", type=DECIMAL, help="Minimum price to accept per AIT")
@click.option("--wallet", default=None, help="Wallet name or file path for signing")
@wallet_password_options
@click.pass_context
def sell(
    ctx,
    ait_amount: Decimal,
    quote_currency: str,
    min_price: Decimal | None,
    wallet: str | None,
    password: str | None,
    password_file: str | None,
    password_stdin: bool,
):
    """Sell AIT for a quote currency using an optional wallet and minimum price."""
    try:
        if ait_amount <= 0:
            abort(ctx, "AIT amount must be greater than 0")

        built = _build_exchange_tx(
            ctx,
            "sell",
            ait_amount,
            quote_currency,
            min_price,
            wallet,
            password,
            password_file=password_file,
            password_stdin=password_stdin,
        )
        if built is None:
            return
        tx_data, order_id, http_client = built

        try:
            response = http_client.post(TX_SUBMIT_PATH, json=tx_data)
            success("Sell order created successfully!")
            success(f"Order ID: {order_id}")
            success(f"Selling {ait_amount} AIT for {quote_currency}")

            if min_price:
                success(f"Min price: {min_price:.8f} {quote_currency}/AIT")

            order_info = {
                "Order ID": order_id,
                "Pair": tx_data["payload"]["pair"],
                "Side": "SELL",
                "Amount": f"{ait_amount} AIT",
                "Min Price": f"{min_price:.8f} {quote_currency}/AIT" if min_price else "Market",
                "Status": "open",
                "User": tx_data["from"][:16] + "...",
                "Island": tx_data["payload"]["island_id"][:16] + "...",
            }
            fmt = ctx.obj.get("output_format", "table")
            if fmt in ("json", "yaml"):
                # #2438: two output() calls under json/yaml emit two JSON
                # documents back to back — unparseable. One document instead.
                output({"order": order_info, "transaction": response}, fmt)
            else:
                output(order_info, fmt)
                output(response, fmt, title="Transaction")
        except NetworkError as e:
            abort(ctx, f"Network error submitting transaction: {e}", from_exception=e)
    except _OPS_ERRORS as e:
        abort(ctx, f"Error creating sell order: {str(e)}", from_exception=e)


def _order_payload(order: dict[str, Any]) -> dict[str, Any]:
    return order.get("payload") or order


def _simulated_notice(what: str, simulated: bool) -> str:
    """Warn and return the " (Simulated)" title suffix for fallback data.

    Simulated rows must never be mistakable for live exchange state (#2204).
    """
    if not simulated:
        return ""
    warning(f"Exchange RPC unreachable — showing SIMULATED {what} data, not live state")
    return " (Simulated)"


def _fetch_exchange_transactions(http_client: AITBCHTTPClient, params: dict[str, Any]) -> list[Any]:
    """Fetch EXCHANGE rows, merging ``status=cancelled`` rows when asking for open ones.

    The RPC ``status`` filter matches the payload status, so ``status=open``
    excludes cancel action rows entirely — ``_apply_cancels`` would then see
    no cancels and cancelled orders would read as open forever. Fetch the
    cancelled rows too so cancel correlation works (#2338).

    #4656: ``status=cancelled`` is the mirror image — the RPC returns only
    cancel action rows, which ``_apply_cancels`` then drops, leaving nothing
    to flip. Fetch without the status filter so the order rows are present
    for correlation; a pair-filtered fetch still needs the cancel merge
    because cancel rows carry no ``pair``.
    """
    if params.get("status") == "cancelled":
        wide = {k: v for k, v in params.items() if k != "status"}
        rows = _transaction_rows(http_client.get_json(TX_QUERY_PATH, params=wide))
        if "pair" in wide:
            cancel_params = {k: v for k, v in wide.items() if k != "pair"}
            cancel_params["status"] = "cancelled"
            seen = {r.get("transaction_id") or r.get("tx_hash") for r in rows}
            for extra in _transaction_rows(http_client.get_json(TX_QUERY_PATH, params=cancel_params)):
                key = extra.get("transaction_id") or extra.get("tx_hash")
                if key not in seen:
                    seen.add(key)
                    rows.append(extra)
        return [r for r in rows if _row_is_sealed(r)]

    rows = _transaction_rows(http_client.get_json(TX_QUERY_PATH, params=params))
    if params.get("status") == "open":
        # Cancel payloads carry action/order_id/user_id/status/island_id but
        # no "pair" — keeping the pair filter would exclude every cancel row
        # and orderbook/rates would keep counting cancelled orders (#2338
        # residual). order_ids are globally unique, so cross-pair cancels in
        # the merge are harmless: they simply match nothing here.
        cancel_params = {k: v for k, v in params.items() if k != "pair"}
        cancel_params["status"] = "cancelled"
        seen = {r.get("transaction_id") or r.get("tx_hash") for r in rows}
        for extra in _transaction_rows(http_client.get_json(TX_QUERY_PATH, params=cancel_params)):
            key = extra.get("transaction_id") or extra.get("tx_hash")
            if key not in seen:
                seen.add(key)
                rows.append(extra)
    return [r for r in rows if _row_is_sealed(r)]


_BOOK_PAGE_SIZE = 500  # the RPC clamps limit to 500
_BOOK_MAX_PAGES = 10  # hard cap: 5000 EXCHANGE txs scanned per command


def _live_book_orders(
    http_client: AITBCHTTPClient,
    island_id: str,
    done: Any,
) -> tuple[list[dict[str, Any]], bool]:
    """Paged newest->oldest EXCHANGE scan returning live (uncancelled) order payloads.

    #2506: cancel rows carry no ``pair`` and a ``cancelled`` payload status,
    so a status/pair-filtered query can never see them (#2338 needed a
    second merge query that had its own window). Scanning the stream
    unfiltered with ``before_id`` paging folds every cancel into
    ``_apply_cancels``; a cancel is always newer than its order, so an
    early stop never misses one.

    ``done(live_payloads)`` is evaluated after each page — True stops the
    scan. Returns ``(live order payloads, truncated)``; truncated is True
    when the page cap stopped the scan with history possibly remaining.
    """
    rows: list[dict[str, Any]] = []
    before_id: int | None = None
    live: list[dict[str, Any]] = []
    for _ in range(_BOOK_MAX_PAGES):
        params: dict[str, Any] = {
            "transaction_type": "EXCHANGE",
            "island_id": island_id,
            "limit": _BOOK_PAGE_SIZE,
        }
        if before_id is not None:
            params["before_id"] = before_id
        page = _transaction_rows(http_client.get_json(TX_QUERY_PATH, params=params))
        if not page:
            return live, False
        rows.extend(r for r in page if _row_is_sealed(r))
        kept, _cancelled = _apply_cancels(rows)
        live = [
            payload
            for row in kept
            if isinstance((payload := row.get("payload") or row), dict)
            and payload.get("status") == "open"
            and payload.get("order_id")
        ]
        if done(live):
            return live, False
        ids = [tid for r in page if isinstance((tid := r.get("transaction_id")), int)]
        if not ids or len(page) < _BOOK_PAGE_SIZE:
            return live, False
        before_id = min(ids)
    return live, True


def _orderbook_transactions(rpc_endpoint: str, island_id: str, pair: str, limit: int) -> tuple[list[Any], bool]:
    """Query open exchange orders; simulated fallback when the RPC is down.

    Returns ``(transactions, simulated)`` — callers MUST surface the flag so
    simulated rows are never mistaken for live order-book state (#2204).
    """
    http_client = AITBCHTTPClient(base_url=rpc_endpoint, timeout=10)
    simulated = False
    try:
        # #2506: page until the pair has `limit` live orders on each side —
        # the old single 2x-limit window let cancelled rows eat the slots
        # and could return far fewer than `limit` live orders.
        def _enough(live: list[dict[str, Any]]) -> bool:
            buys = sum(1 for p in live if p.get("pair") == pair and p.get("side") == "buy")
            sells = sum(1 for p in live if p.get("pair") == pair and p.get("side") == "sell")
            return buys >= limit and sells >= limit

        live, truncated = _live_book_orders(http_client, island_id, _enough)
        if truncated:
            warning(f"Order book scan hit the {_BOOK_MAX_PAGES * _BOOK_PAGE_SIZE}-row cap — the book may be incomplete")
        transactions = [p for p in live if p.get("pair") == pair]
    except NetworkError:
        transactions = _simulated_orderbook_transactions(pair, limit)
        simulated = True
    return transactions, simulated


def _split_sorted_orders(transactions) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Split transactions into (buy_orders desc by max_price, sell_orders asc by min_price)."""
    buy_orders = []
    sell_orders = []

    for order in transactions:
        if not isinstance(order, dict):
            continue
        payload = _order_payload(order)
        if payload.get("side") == "buy":
            buy_orders.append(payload)
        elif payload.get("side") == "sell":
            sell_orders.append(payload)

    # Sort buy orders by price descending (highest first)
    buy_orders.sort(key=lambda x: _as_decimal(x.get("max_price", 0)), reverse=True)
    # Sort sell orders by price ascending (lowest first)
    sell_orders.sort(key=lambda x: _as_decimal(x.get("min_price", 0)))
    return buy_orders, sell_orders


def _orderbook_row(order: dict[str, Any], price_key: str, quote_symbol: str) -> dict[str, str]:
    price = _as_decimal(order.get(price_key, 0))
    amount = _as_decimal(order.get("amount", 0))
    return {
        "Price": f"{price:.8f}",
        "Amount": f"{amount:.4f} AIT",
        "Total": f"{price * amount:.8f} {quote_symbol}",
        "User": order.get("user_id", "")[:16] + "...",
        # Full order_id — `cancel --order-id` needs it verbatim (#2399).
        "Order": order.get("order_id", ""),
    }


def _print_orderbook_side(ctx, orders, pair: str, limit: int, *, price_key: str, title: str) -> None:
    if not orders:
        return
    quote_symbol = pair.split("/")[1]
    rows = [_orderbook_row(order, price_key, quote_symbol) for order in orders[:limit]]
    output(rows, ctx.obj.get("output_format", "table"), title=title, disable_numparse=True)


def _print_orderbook_spread(pair: str, sell_orders, buy_orders) -> None:
    """Print spread info when both sides of the book are non-empty."""
    if not (sell_orders and buy_orders):
        return
    quote_symbol = pair.split("/")[1]
    best_ask = _as_decimal(sell_orders[0].get("min_price", 0))
    best_bid = _as_decimal(buy_orders[0].get("max_price", 0))
    spread = best_ask - best_bid
    if best_bid > 0:
        spread_pct = (spread / best_bid) * 100
        info(f"Spread: {spread:.8f} ({spread_pct:.4f}%)")
        info(f"Best Bid: {best_bid:.8f} {quote_symbol}/AIT")
        info(f"Best Ask: {best_ask:.8f} {quote_symbol}/AIT")


@exchange_island.command(
    epilog="""Examples:

  aitbc exchange-island orderbook --pair AIT/ETH

  aitbc exchange-island orderbook --pair AIT/ETH --limit 50"""
)
@click.option("--pair", "pair", required=True, type=click.Choice(SUPPORTED_PAIRS), help="The Pair.")
@click.option("--limit", type=int, default=20, help="Order book depth")
@click.pass_context
def orderbook(ctx, pair: str, limit: int):
    """View the order book for a supported trading pair."""
    try:
        # Load island credentials
        credentials = safe_load_credentials()
        if not credentials:
            return
        rpc_endpoint = get_rpc_endpoint()
        island_id = get_island_id()

        transactions, simulated = _orderbook_transactions(rpc_endpoint, island_id, pair, limit)
        marker = _simulated_notice("order book", simulated)
        buy_orders, sell_orders = _split_sorted_orders(transactions)

        if not buy_orders and not sell_orders:
            info(f"No open orders for {pair}")
            return

        # Display sell orders (asks)
        _print_orderbook_side(
            ctx, sell_orders, pair, limit, price_key="min_price", title=f"Sell Orders (Asks) - {pair}{marker}"
        )
        # Display buy orders (bids)
        _print_orderbook_side(ctx, buy_orders, pair, limit, price_key="max_price", title=f"Buy Orders (Bids) - {pair}{marker}")

        # Calculate spread if both exist
        _print_orderbook_spread(pair, sell_orders, buy_orders)
    except _OPS_ERRORS as e:
        abort(ctx, f"Error fetching order book: {str(e)}", from_exception=e)


@exchange_island.command(
    epilog="""Examples:

  aitbc exchange-island rates

  aitbc --output json exchange-island rates"""
)
@click.pass_context
def rates(ctx):
    """View current exchange rates for AIT/ETH on the island exchange."""
    try:
        # Load island credentials
        credentials = safe_load_credentials()
        if not credentials:
            return
        rpc_endpoint = get_rpc_endpoint()
        island_id = get_island_id()

        # Query blockchain for exchange orders to calculate rates.
        # #2506: one paged scan covers every pair — per-pair windows let
        # cancels eat the slots and truncated each pair independently.
        rates_data = []
        any_simulated = False

        http_client = AITBCHTTPClient(base_url=rpc_endpoint, timeout=10)
        try:
            live, truncated = _live_book_orders(http_client, island_id, lambda _live: False)
            if truncated:
                warning(
                    f"Rates scan hit the {_BOOK_MAX_PAGES * _BOOK_PAGE_SIZE}-row cap — "
                    "order counts and best prices may be incomplete"
                )
        except NetworkError:
            live = [o for pair in SUPPORTED_PAIRS for o in _simulated_orders_for_pair(pair, 100)]
            any_simulated = True

        for pair in SUPPORTED_PAIRS:
            orders = [o for o in live if o.get("pair") == pair]

            # Calculate rates from order book
            buy_orders = [o for o in orders if o.get("side") == "buy"]
            sell_orders = [o for o in orders if o.get("side") == "sell"]

            # Get best bid and ask
            best_bid = max([_as_decimal(o.get("max_price", 0)) for o in buy_orders]) if buy_orders else Decimal(0)
            best_ask = min([_as_decimal(o.get("min_price", 0)) for o in sell_orders]) if sell_orders else Decimal(0)

            # Calculate mid price
            mid_price = (best_bid + best_ask) / 2 if best_bid > 0 and best_ask > 0 else Decimal(0)

            rates_data.append(
                {
                    "Pair": pair,
                    "Best Bid": f"{best_bid:.8f}" if best_bid > 0 else "N/A",
                    "Best Ask": f"{best_ask:.8f}" if best_ask > 0 else "N/A",
                    "Mid Price": f"{mid_price:.8f}" if mid_price > 0 else "N/A",
                    "Buy Orders": len(buy_orders),
                    "Sell Orders": len(sell_orders),
                }
            )

        output(
            rates_data,
            ctx.obj.get("output_format", "table"),
            title=f"Exchange Rates{_simulated_notice('rates', any_simulated)}",
            disable_numparse=True,
        )

    except _OPS_ERRORS as e:
        abort(ctx, f"Error viewing exchange rates: {str(e)}", from_exception=e)


@exchange_island.command(
    epilog="""Examples:

  aitbc exchange-island orders

  aitbc exchange-island orders --status open --pair AIT/ETH"""
)
@click.option("--user", help="Filter by user ID")
@click.option("--status", help="Filter by status (open, filled, partially_filled, cancelled)")
@click.option("--pair", type=click.Choice(SUPPORTED_PAIRS), help="Filter by trading pair")
@click.pass_context
def orders(ctx, user: str | None, status: str | None, pair: str | None):
    """List exchange orders, optionally filtered by user, status, or pair."""
    try:
        # Load island credentials
        credentials = safe_load_credentials()
        if not credentials:
            return
        rpc_endpoint = get_rpc_endpoint()
        island_id = get_island_id()

        # Query blockchain for exchange orders
        params = {"transaction_type": "EXCHANGE", "island_id": island_id}
        if user:
            params["user_id"] = user
        if status:
            params["status"] = status
        if pair:
            params["pair"] = pair

        http_client = AITBCHTTPClient(base_url=rpc_endpoint, timeout=10)
        simulated = False
        try:
            orders = _fetch_exchange_transactions(http_client, params)
        except NetworkError:
            orders = _simulated_order_list(user, status, pair, island_id)
            simulated = True

        orders, _cancelled_ids = _apply_cancels(orders)
        if status:
            orders = [o for o in orders if ((o.get("payload") or o).get("status") == status)]
        if not orders:
            info("No exchange orders found")
            return

        # Format output
        orders_data = []
        for order in orders:
            payload = order.get("payload") or order
            amount = _as_decimal(payload.get("amount", 0))
            raw_price = payload.get("max_price") or payload.get("min_price")
            price = _as_decimal(raw_price) if raw_price else Decimal(0)
            orders_data.append(
                {
                    # Full order_id — `cancel --order-id` needs it verbatim (#2399).
                    "Order ID": payload.get("order_id", ""),
                    "Pair": payload.get("pair"),
                    "Side": payload.get("side", "").upper(),
                    "Amount": f"{amount:.4f} AIT",
                    "Price": f"{price:.8f}" if raw_price else "Market",
                    "Status": payload.get("status"),
                    "User": payload.get("user_id", "")[:16] + "...",
                    "Created": payload.get("created_at", "")[:19],
                }
            )

        output(
            orders_data,
            ctx.obj.get("output_format", "table"),
            title=f"Exchange Orders ({island_id[:16]}...){_simulated_notice('orders', simulated)}",
            disable_numparse=True,
        )

    except _OPS_ERRORS as e:
        abort(ctx, f"Error listing orders: {str(e)}", from_exception=e)


@exchange_island.command(
    epilog="""Examples:

  aitbc exchange-island cancel --order-id order-123 --wallet wallet-1"""
)
@click.option("--order-id", "order_id", required=True, help="The Order id.")
@click.option("--wallet", default=None, help="Wallet name or file path for signing")
@wallet_password_options
@click.pass_context
def cancel(ctx, order_id: str, wallet: str | None, password: str | None, password_file: str | None, password_stdin: bool):
    """Cancel an exchange order by its order ID.

    Submits a signed EXCHANGE transaction — the wallet must be the order's
    owner (buy/sell set user_id to the wallet address)."""
    try:
        # Load island credentials
        credentials = safe_load_credentials()
        if not credentials:
            return
        rpc_endpoint = get_rpc_endpoint()
        chain_id = get_chain_id()
        island_id = get_island_id()

        address, private_key, _wallet_name = load_wallet_for_payment(
            ctx, wallet, password=password, password_file=password_file, password_stdin=password_stdin
        )
        if not private_key:
            abort(ctx, f"Wallet '{_wallet_name}' has no usable private key; use a file wallet with --wallet")
            return

        http_client = AITBCHTTPClient(base_url=rpc_endpoint, timeout=10)

        # #4906: refuse before signing — a non-owner cancel seals but the
        # book ignores it, so the old flow burned a fee for a no-op.
        ownership_error = _verify_cancel_ownership(http_client, island_id, order_id, address)
        if ownership_error:
            abort(ctx, ownership_error)

        account = http_client.get(f"{ACCOUNT_PATH}/{address}", params={"chain_id": chain_id})
        # #4406: same fabricated-nonce-0 refusal as the order path.
        nonce = account.get("nonce") if isinstance(account, dict) else None
        if nonce is None:
            abort(ctx, f"Account lookup for {address} returned no nonce — refusing to sign at a guessed nonce")
            raise AssertionError("unreachable: abort always raises")
        nonce = _pending_aware_nonce(http_client, address, int(nonce), chain_id)

        cancel_payload: dict[str, Any] = {
            "action": "cancel",
            "order_id": order_id,
            "user_id": address,
            "status": "cancelled",
            "cancelled_at": datetime.now(UTC).isoformat(),
            "island_id": island_id,
            "chain_id": chain_id,
            # TransactionRequest.validate_payload injects missing "to"/"amount"
            # into payload after signing would happen, breaking the signature —
            # set them explicitly so the verified bytes match the signed bytes.
            "to": address,
            "amount": "0",
        }
        tx_data: dict[str, Any] = {
            "from": address,
            "to": address,
            "amount": 0,
            "fee": DEFAULT_TX_FEE_UNITS,
            "nonce": nonce,
            "type": "EXCHANGE",
            "chain_id": chain_id,
            "payload": cancel_payload,
        }
        tx_data["signature"] = _sign_exchange_tx(tx_data, private_key)

        try:
            resp = http_client.post(TX_SUBMIT_PATH, json=tx_data)
            tx_hash = resp.get("tx_hash") or resp.get("transaction_hash") or ""
            success(f"Order {order_id} cancelled successfully!" + (f" tx: {tx_hash}" if tx_hash else ""))
        except NetworkError as e:
            abort(ctx, f"Network error submitting transaction: {e}", from_exception=e)

    except _OPS_ERRORS as e:
        abort(ctx, f"Error cancelling order: {str(e)}", from_exception=e)
