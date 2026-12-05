"""
Market offer commands: list, cancel, status, match, providers, offer
"""

import hashlib
import ipaddress
import json
import re
import subprocess
import socket
import time
from datetime import datetime
from decimal import Decimal
from typing import Any, cast
from urllib.parse import quote, urlparse

import click
from tabulate import tabulate

from aitbc.config.hub import normalize_hub_base
from aitbc.exceptions import AITBCError
from aitbc.utils.units import DEFAULT_TX_FEE_UNITS

from ...config import _resolve_market_api_key, get_config
from ...utils import DECIMAL, OUTPUT_FORMAT_OPTION, error, info, output, resolve_output_format, success, warning
from ...utils.http_client import AITBCHTTPClient, NetworkError, get_logger, normalize_base_url, server_answered_status
from aitbc.crypto.crypto import sign_transaction_data
from aitbc.market.offer_registration import offer_body_hash, registration_message

# Initialize logger
logger = get_logger(__name__)


from ._group import market
from . import get_chain_id, get_island_id, get_market_wallet, get_next_nonce, safe_load_credentials
from .escrow import _get_blockchain_rpc_url, _get_rpc_client
from ...utils.error_handling import CLIError, abort

# Expected failure surface for the offer fallbacks below (#1860): aitbc/CLI
# error hierarchies plus filesystem, parse and data-shape builtins.
_OFFERS_ERRORS = (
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


def _is_wallet_address(value: str | None) -> bool:
    """Return True if value looks like a wallet address, not an agent/miner id."""
    if not value:
        return False
    value = str(value).strip()
    return value.startswith("0x") or (value.startswith("aitbc1") and len(value) > 12)


# Placeholder provider/node ids stress harnesses leave behind (#2435). They
# can never have a reputation profile, so probing them only 404-spams the
# coordinator on every `market list` (#2750). Same set as economics.py and
# the market catalog's unservable-sentinel rule.
_SENTINEL_IDENTITIES = {"default", "none", "n/a"}


def _is_sentinel_identity(value: Any) -> bool:
    return str(value or "").strip().lower() in _SENTINEL_IDENTITIES


def _compute_plugin_id(service_type: str, model: str) -> str:
    """Derive the plugin_id used by the market service."""
    return f"{service_type}-{model.replace(':', '-')}"


def _to_decimal(value: Any) -> Decimal:
    """Convert an offer price to Decimal for stable sorting."""
    if value is None:
        return Decimal("0")
    if isinstance(value, Decimal):
        return value
    try:
        return Decimal(str(value))
    except (TypeError, ValueError, ArithmeticError):
        return Decimal("0")


def _is_active(status: Any) -> bool:
    return str(status).lower() in ("active", "available", "open")


def _hub_base_url(config) -> str:
    """Resolve the hub base URL for cross-node queries.

    Delegates to :func:`aitbc.config.hub.normalize_hub_base`: an explicit
    scheme wins, localhost maps to ``http://``, other bare hosts to
    ``https://``, and on the hub itself the configured host resolves to the
    local nginx because the public name cannot hairpin back.
    """
    hub_host = getattr(config, "hub_discovery_url", None) or "hub.aitbc.invalid"
    return normalize_hub_base(hub_host) or hub_host


def _candidate_bases(hub_url: str, config) -> list[str]:
    """Bases to try for hub-facing reads: the hub first, then the local market service.

    The local fallback covers the cases where the hub name is unreachable
    from this node — running on the hub itself (the public name resolves to
    the TLS edge, which the node cannot hairpin back to), or the edge being
    down while the node is fine.
    """
    bases = [hub_url]
    local = str(getattr(config, "market_service_url", "") or "").rstrip("/")
    if local and local != hub_url:
        bases.append(local)
    return bases


def _reputation_for_offer(http_client: AITBCHTTPClient, coordinator_url: str, offer: dict[str, Any]) -> None:
    """Enrich an offer with coordinator trust score, if available."""
    agent_id = offer.get("provider_address") or offer.get("node_id") or ""
    if not agent_id or _is_wallet_address(agent_id):
        return
    for candidate in (agent_id, offer.get("node_id", "")):
        if not candidate or _is_wallet_address(candidate) or _is_sentinel_identity(candidate):
            continue
        if candidate in ("aitbc3", "aitbc3-provider") or "-provider" in candidate:
            continue
        try:
            profile = http_client.get(f"{coordinator_url}/reputation/profile/{candidate}")
            if profile and "error" not in profile:
                offer["trust_score"] = float(profile.get("trust_score", 0) or 0)
                offer["reputation_level"] = profile.get("reputation_level", "")
                offer["jobs_completed"] = int(profile.get("jobs_completed", 0) or 0)
                return
        except _OFFERS_ERRORS as e:
            logger.debug("No reputation profile for %s: %s", candidate, e)


def _reputation_score(offer: dict[str, Any]) -> tuple[float, float, int, int]:
    """Return normalized reputation and supporting count.

    Prefer canonical coordinator trust score (0-1000) when available; otherwise
    fall back to market avg_rating (0-5) and rating_count.
    """
    trust_score = offer.get("trust_score")
    if trust_score is not None:
        return (float(trust_score) / 1000.0, 1.0, int(offer.get("jobs_completed", 0) or 0), 0)
    avg_rating = float(offer.get("avg_rating", 0) or 0)
    rating_count = int(offer.get("rating_count", 0) or 0)
    return (avg_rating / 5.0, 0.0, rating_count, 0)


def _reputation_key(offer: dict[str, Any]) -> tuple[float, float, int, Decimal, bool, int]:
    """Sort by reputation desc, then price asc, then availability desc."""
    reputation, has_trust, count, _ = _reputation_score(offer)
    price = _to_decimal(offer.get("price", 0))
    available = _is_active(offer.get("status"))
    capacity = int(offer.get("capacity", 0) or 0)
    return (-reputation, -has_trust, -count, price, not available, -capacity)


def _price_key(offer: dict[str, Any]) -> tuple[Decimal, float, float, float, bool, int]:
    """Sort by price asc, then reputation desc, availability desc."""
    price = _to_decimal(offer.get("price", 0))
    reputation, has_trust, count, _ = _reputation_score(offer)
    available = _is_active(offer.get("status"))
    capacity = int(offer.get("capacity", 0) or 0)
    return (price, -reputation, -has_trust, -count, not available, -capacity)


def _availability_key(offer: dict[str, Any]) -> tuple[bool, int, float, float, float, Decimal]:
    """Sort by availability (active first), then capacity desc, reputation, price."""
    available = _is_active(offer.get("status"))
    capacity = int(offer.get("capacity", 0) or 0)
    reputation, has_trust, count, _ = _reputation_score(offer)
    price = _to_decimal(offer.get("price", 0))
    return (not available, -capacity, -reputation, -has_trust, -count, price)


def _sort_offers(offers: list[dict[str, Any]], sort: str) -> list[dict[str, Any]]:
    """Sort market offers according to the selected sort mode."""
    if sort == "reputation":
        return sorted(offers, key=_reputation_key)
    if sort == "price":
        return sorted(offers, key=_price_key)
    if sort == "availability":
        return sorted(offers, key=_availability_key)
    # default is the same as reputation, but we keep a named branch above
    return sorted(offers, key=_reputation_key)


def _discover_local_gpus() -> list[dict[str, Any]]:
    """Discover local NVIDIA GPUs with full specs via nvidia-smi."""
    try:
        result = subprocess.run(
            [
                "nvidia-smi",
                "--query-gpu=index,name,memory.total,compute_cap,uuid",
                "--format=csv,noheader,nounits",
            ],
            capture_output=True,
            text=True,
            timeout=5,
        )
        if result.returncode != 0:
            logger.debug("nvidia-smi query failed: %s", result.stderr)
            return []
        gpus = []
        for line in result.stdout.strip().split("\n"):
            if not line:
                continue
            parts = [p.strip() for p in line.split(",")]
            if len(parts) < 3:
                continue
            gpus.append(
                {
                    "index": str(int(parts[0])),
                    "name": parts[1],
                    "memory_gb": int(parts[2]) // 1024,
                    "compute_capability": parts[3] if len(parts) > 3 else "",
                    "uuid": parts[4] if len(parts) > 4 else "",
                }
            )
        return gpus
    except FileNotFoundError:
        logger.debug("nvidia-smi not found - GPU discovery skipped")
        return []
    except subprocess.TimeoutExpired:
        logger.debug("nvidia-smi timeout - GPU discovery skipped")
        return []
    except (OSError, subprocess.SubprocessError, ValueError, TypeError, AttributeError, RuntimeError) as e:
        logger.debug("Error running nvidia-smi: %s", e)
        return []


@market.command(
    name="list",
    epilog="""Examples:

  aitbc market list

  aitbc market list --provider provider-1""",
)
@click.option("--provider", help="Filter by provider address")
@click.option("--status", help="Filter by status (active, inactive, all)")
@click.option("--service-type", help="Filter by service type (ollama, whisper, ffmpeg)")
@click.option(
    "--sort",
    type=click.Choice(["reputation", "price", "availability", "default"]),
    default="default",
    help="Sort order: reputation (rating desc, then price), price (asc), availability (active first, capacity), default (reputation, price, availability)",
)
@click.option("--mine", is_flag=True, help="Show only offers published by the local wallet/node")
@OUTPUT_FORMAT_OPTION
@click.pass_context
def list_offers(
    ctx,
    provider: str | None,
    status: str | None,
    service_type: str | None,
    sort: str,
    mine: bool,
    output_format: str,
):
    """List blockchain market offers and bids, optionally filtered."""
    try:
        fmt = resolve_output_format(ctx, output_format)
        config = get_config()
        hub_url = _hub_base_url(config)
        # "all" means no status filter — normalize before it reaches the API
        # params, _filter_offers and _chain_offer_row alike.
        status = None if (status or "").lower() == "all" else status

        # Resolve the local identity when --mine is used.
        my_address: str | None = None
        my_node_id: str | None = None
        if mine:
            try:
                my_address, _, _ = get_market_wallet(ctx, require_private_key=False)
            # wallet lookup may abort(); --mine degrades to unfiltered
            except Exception as e:  # noqa: BLE001
                logger.debug("market wallet lookup failed: %s", type(e).__name__)
                my_address = None
            my_node_id = hashlib.sha256(socket.gethostname().encode()).hexdigest()

        api_offers = _list_offers_via_market_api(
            _candidate_bases(hub_url, config), config, fmt, provider, status, service_type, sort, mine, my_address, my_node_id
        )
        if api_offers:
            return
        # ``[]`` means at least one market API base answered with an empty
        # list; ``None`` means no base answered at all.
        any_answered = api_offers is not None

        # Fallback to blockchain query (original approach)
        transactions, chain_answered = _collect_market_txs(hub_url, config)
        any_answered = any_answered or chain_answered

        # Format output for market offers (blockchain data)
        blockchain_data: list[dict[str, Any]] = []
        for tx in transactions:
            row = _chain_offer_row(tx, status, provider, service_type, mine, my_address, my_node_id)
            if row is not None:
                blockchain_data.append(row)

        if blockchain_data:
            output(blockchain_data, fmt, title="Hardware+Software Bundle Offers")
            return

        if any_answered:
            # A real empty answer: print an honest empty-state message
            # instead of a bare ``[]`` that reads like a broken command
            # (#2225). Machine-readable formats still get a parseable
            # empty list on stdout.
            _report_no_offers(fmt, provider, status, service_type, mine)
            return

        abort(
            ctx,
            "No market data source answered (market API, hub RPC and blockchain RPC all unreachable)",
        )

    except CLIError:
        # abort() already printed the error once — re-raise so the process
        # exits with the CLIError's own exit code (matching the JSON payload).
        raise
    except Exception as e:
        error(f"Error listing GPU market: {str(e)}")
        raise click.Abort() from e


def _report_no_offers(fmt: str, provider: str | None, status: str | None, service_type: str | None, mine: bool) -> None:
    """Print an honest empty result for `market list` (#2225).

    Table output gets a plain-language line; machine-readable formats keep
    a parseable empty list on stdout while the message goes to stderr via
    ``info`` (see ``_status_stderr``).
    """
    filters = []
    if service_type:
        filters.append(f"service_type={service_type}")
    if provider:
        filters.append(f"provider={provider}")
    if status:
        filters.append(f"status={status}")
    if mine:
        filters.append("published by the local wallet/node")
    suffix = f" ({', '.join(filters)})" if filters else ""
    info(f"No market offers found{suffix}.")
    if fmt != "table":
        output([], fmt)


def _offer_row(offer: dict[str, Any]) -> dict[str, Any]:
    provider_addr = offer.get("provider_address", "N/A") or "N/A"
    public_ep = offer.get("public_endpoint", "N/A") or "N/A"
    return {
        "Offer ID": offer.get("offer_id", "N/A"),
        "Plugin ID": offer.get("plugin_id", "N/A"),
        "Service Type": offer.get("service_type", "N/A"),
        "Model": offer.get("model", "N/A"),
        "Price": f"{offer.get('price', 0)} {offer.get('price_unit', 'units')}",
        "Provider": provider_addr[:16] + "..." if len(provider_addr) > 16 else provider_addr,
        "Node ID": offer.get("node_id", "N/A"),
        "GPU": f"{offer.get('gpu_name', 'N/A')} ({offer.get('gpu_device', 'N/A')})",
        "Memory (GB)": offer.get("gpu_memory_gb") or "N/A",
        "Disk Quota (MB)": offer.get("disk_quota_mb") if offer.get("disk_quota_mb") is not None else "N/A",
        "Endpoint": public_ep[:30] + "..." if len(public_ep) > 30 else public_ep,
        "Status": offer.get("status", "unknown"),
        "Rating": f"{offer.get('trust_score', 0) / 1000:.2f} trust"
        if offer.get("trust_score") is not None
        else f"{offer.get('avg_rating', 0):.1f} ({offer.get('rating_count', 0)} reviews)",
    }


def _filter_offers(offers, provider, status, service_type, mine, my_address, my_node_id):
    """Apply the optional provider/status/service-type/--mine filters."""
    if provider:
        offers = [o for o in offers if o.get("provider_address") == provider]
    if status:
        offers = [o for o in offers if o.get("status") == status]
    if service_type:
        offers = [o for o in offers if o.get("service_type") == service_type]
    if mine:
        offers = [o for o in offers if o.get("provider_address") == my_address or o.get("node_id") == my_node_id]
    return offers


def _log_market_base_failure(index: int, base: str, kind: str, exc: BaseException) -> None:
    """Log a failed market-API base: warn on the primary, debug on fallbacks.

    Fallback bases (e.g. the local market service at 127.0.0.1:8102, absent
    on customer nodes) are opportunistic — a warning per dead fallback used
    to be the only output of an otherwise successful empty list (#2225).
    If every source fails, abort() reports it.
    """
    if index == 0:
        logger.warning("%s at %s: %s", kind, base, exc)
    else:
        logger.debug("%s fallback at %s: %s", kind, base, exc)


def _list_offers_via_market_api(
    bases, config, fmt, provider, status, service_type, sort, mine, my_address, my_node_id
) -> list[dict[str, Any]] | None:
    """Try the market service API on each candidate base.

    Returns the printed offer list when a base answered with data, ``[]``
    when at least one base answered but every answer was empty, and
    ``None`` when no base answered at all — the distinction an empty
    ``[]`` output needs: a real empty list is only honest when a source
    actually responded.
    """
    answered = False
    for index, base in enumerate(bases):
        try:
            http_client = AITBCHTTPClient(base_url=base, timeout=15)

            # Build query parameters
            params: dict[str, Any] = {}
            if service_type:
                params["service_type"] = service_type
            if status:
                params["status"] = status

            result = http_client.get("/v1/market/offer", params=params)

            if not (result and "offers" in result):
                continue
            answered = True
            offers = _filter_offers(result["offers"] or [], provider, status, service_type, mine, my_address, my_node_id)
            if not offers:
                continue

            # Enrich offers with canonical coordinator reputation data.
            # The /reputation/... path is relative to the /v1 root, so
            # normalize the configured URL (service root or .../v1).
            coordinator_url = normalize_base_url(config.coordinator_api_url or base)
            for offer in offers:
                _reputation_for_offer(http_client, coordinator_url, offer)

            # Sort deterministically by live reputation (trust score > avg rating).
            offers = _sort_offers(offers, sort)

            output([_offer_row(offer) for offer in offers], fmt)
            success(f"Found {len(offers)} market offers")
            return offers
        except NetworkError as e:
            _log_market_base_failure(index, base, "Market service not available", e)
        except _OFFERS_ERRORS as e:
            _log_market_base_failure(index, base, "Error querying market service", e)
    return [] if answered else None


def _collect_market_txs(hub_url: str, config) -> tuple[list[dict[str, Any]], bool]:
    """Collect GPU_MARKET transactions from the hub, then local RPC.

    Returns ``(transactions, answered)`` — ``answered`` is True when at
    least one endpoint responded (even with an empty list), False when
    every endpoint was unreachable.
    """
    transactions: list[dict[str, Any]] = []
    answered = False
    try:
        # Query hub directly (HTTP) for confirmed GPU_MARKET transactions.
        # The type filter must be server-side: an unfiltered newest-500 scan
        # silently drops old-but-active offers once the chain outgrows the
        # window (whisper's tx_8 listing, #2307).
        http_client = AITBCHTTPClient(base_url=hub_url, timeout=15)
        result = http_client.get_json("/rpc/transactions", params={"transaction_type": "GPU_MARKET", "limit": 500})
        answered = True
        if isinstance(result, list):
            # Filter by payload action since the endpoint returns all tx
            # sub-actions under the GPU_MARKET type.
            transactions = [
                tx
                for tx in result
                if isinstance(tx, dict)
                and isinstance(tx.get("payload"), dict)
                and tx["payload"].get("action") in ("offer", "bid", "cancel", "accept", "software_offer")
            ]
            logger.debug("Found %s GPU_MARKET transactions from hub", len(transactions))

        # Also check hub mempool for pending transactions
        if not transactions:
            mempool = http_client.get("/rpc/mempool")
            if mempool and isinstance(mempool, dict) and "transactions" in mempool:
                transactions = [tx for tx in mempool["transactions"] if tx.get("type") == "GPU_MARKET"]
                logger.debug("Found %s GPU_MARKET transactions in hub mempool", len(transactions))
    except NetworkError as e:
        # Warning, not error: this is a best-effort probe with a local-RPC
        # fallback, and the abort() path reports when nothing answers.
        logger.warning("Network error querying hub: %s", e)
        # Fallback to local blockchain RPC
        try:
            http_client = AITBCHTTPClient(base_url=config.blockchain_rpc_url, timeout=10)
            result = http_client.get_json("/rpc/transactions", params={"transaction_type": "GPU_MARKET", "limit": 200})
            answered = True
            if isinstance(result, list):
                transactions = [tx for tx in result if isinstance(tx, dict)]
        except NetworkError:
            logger.debug("Local blockchain RPC unavailable for transactions", exc_info=True)
    return transactions, answered


def _offer_rating(offer_id: str) -> str:
    """Rating string for an offer id via the local market service, or N/A."""
    try:
        client = AITBCHTTPClient(base_url="http://localhost:8102", timeout=5)
        if offer_id:
            service_response = client.get(f"/v1/market/offer-by-id/{offer_id}")
            if service_response and not service_response.get("error"):
                avg_rating = service_response.get("avg_rating", 0.0)
                rating_count = service_response.get("rating_count", 0)
                if rating_count > 0:
                    return f"⭐ {avg_rating:.1f} ({rating_count})"
    except _OFFERS_ERRORS:
        logger.debug("Market service not available, skip ratings", exc_info=True)
    return "N/A"


def _tx_payload(tx: dict[str, Any]) -> dict[str, Any] | None:
    """Unwrap the payload from a mempool (flat) or mined-block (nested) tx."""
    if "payload" in tx:
        payload = tx["payload"]
        if isinstance(payload, str):
            try:
                parsed: dict[str, Any] = json.loads(payload)
                return parsed
            except json.JSONDecodeError:
                logger.debug("Failed to parse transaction payload JSON", exc_info=True)
                return None
        return cast(dict[str, Any], payload)
    if "action" in tx:
        return tx
    return None


def _chain_offer_row(tx, status, provider, service_type, mine, my_address, my_node_id) -> dict[str, Any] | None:
    """Build one output row from a chain tx, or None when filtered out.

    ``service_type`` filters on the ``software_offer`` payload field — the
    same field the "Type" column renders — matching the market-API path's
    ``--service-type`` semantics (#2220). Comparison is case-insensitive
    because payloads store the lowercase choice value while users may type
    either case; a row with no service_type cannot satisfy the filter.
    """
    if not isinstance(tx, dict):
        return None
    payload = _tx_payload(tx)
    if payload is None:
        return None

    # Only show hardware+software bundle offers
    if payload.get("action") != "software_offer":
        return None
    if status and payload.get("status") != status:
        return None
    if provider and payload.get("provider_address") != provider:
        return None
    if service_type and str(payload.get("service_type") or "").lower() != service_type.lower():
        return None
    if mine:
        if payload.get("provider_address") != my_address and payload.get("provider_node_id") != my_node_id:
            return None

    gpu_name = payload.get("gpu_name", "N/A")
    deployment_type = payload.get("deployment_type", "local")
    gpu_device = payload.get("gpu_device", "0")
    gpu_name_display = f"{gpu_name} [GPU {gpu_device}]" if deployment_type == "local" else "N/A (cloud)"

    return {
        "Offer ID": payload.get("offer_id", ""),
        "Plugin ID": payload.get("offer_id", ""),
        "Type": payload.get("service_type", "").upper(),
        "Model": payload.get("model", ""),
        "GPU": gpu_name_display[:35] + "..." if len(gpu_name_display) > 35 else gpu_name_display,
        "Memory (GB)": payload.get("memory_gb", "N/A"),
        "Disk Quota (MB)": payload.get("disk_quota_mb", "N/A"),
        "Price": f"{payload.get('price', 0)} AIT/{payload.get('price_unit', '')}",
        "Rating": _offer_rating(payload.get("offer_id", "")),
        "Status": payload.get("status", "active"),
        "Provider": (payload.get("provider_address", "") or "")[:30] + "...",
        "Description": (payload.get("description", "")[:35] + "...")
        if len(payload.get("description", "")) > 35
        else payload.get("description", ""),
        "Created": payload.get("created_at", "")[:19] if payload.get("created_at") else "N/A",
    }


@market.command(
    name="offer-cancel",
    epilog="""Examples:

  aitbc market offer-cancel --order-ids tx_297

  aitbc market offer-cancel --order-ids tx_297 --order-ids tx_298

Cancel a market job (with refund) with `aitbc market cancel --job-id`; remove a registry entry with
`aitbc market offer-disable --plugin-id`.""",
)
@click.option(
    "--order-ids",
    "order_ids",
    required=True,
    multiple=True,
    help="On-chain listing id to cancel (the listing_id field of /rpc/market/listings, e.g. tx_297); repeat for several.",
)
@click.pass_context
def offer_cancel(ctx, order_ids: tuple[str, ...]):
    """Cancel one or more hardware and software bundle offers by order IDs."""
    try:
        config = get_config()
        credentials = safe_load_credentials()
        if not credentials:
            return
        chain_id = get_chain_id()
        island_id = get_island_id()

        wallet_address, private_key, _ = get_market_wallet(ctx, require_private_key=True)
        if not private_key:
            error("Cancelling an offer requires a wallet private key")
            raise click.Abort()

        if not order_ids:
            error("At least one order_id is required")
            raise click.Abort()

        cancel_data = {
            "from": wallet_address,
            "to": "0x0000000000000000000000000000000000000000",
            "amount": 0,
            "fee": DEFAULT_TX_FEE_UNITS,
            "nonce": get_next_nonce(wallet_address),
            "type": "GPU_MARKET",
            "chain_id": chain_id,
            "payload": {
                "action": "cancel",
                "order_id": order_ids[0],
                "order_ids": list(order_ids),
                "status": "cancelled",
                "island_id": island_id,
                "chain_id": chain_id,
                "created_at": datetime.now().isoformat(),
            },
        }

        cancel_data["signature"] = sign_transaction_data(cancel_data, private_key)

        try:
            hub_url = _hub_base_url(config)
            http_client = AITBCHTTPClient(base_url=hub_url, timeout=10)
            result = http_client.post("/rpc/transactions/market", json=cancel_data)
            success(f"Offer(s) {', '.join(order_ids)} cancelled successfully!")
            output(result, ctx.obj.get("output_format", "table"))
        except NetworkError:
            rpc_url = _get_blockchain_rpc_url(config)
            http_client = AITBCHTTPClient(base_url=rpc_url, timeout=10)
            result = http_client.post("/rpc/transactions/market", json=cancel_data)
            success(f"Offer(s) {', '.join(order_ids)} cancelled successfully!")
            output(result, ctx.obj.get("output_format", "table"))

    except Exception as e:
        error(f"Error cancelling offer: {e}")
        raise click.Abort() from e


@market.command(
    epilog="""Examples:

  aitbc market status

  aitbc market status --output json"""
)
@click.option("--order-id", "order_id", required=True, help="The Order id.")
@click.pass_context
def status(ctx, order_id: str):
    """Check the status of a GPU order including on-chain escrow."""
    try:
        config = get_config()
        blockchain_rpc_url = getattr(config, "blockchain_rpc_url", "http://localhost:8202")
        hub_url = normalize_hub_base(config.hub_discovery_url) or config.hub_discovery_url or blockchain_rpc_url

        # Query blockchain for transaction status, then escrow state —
        # primary RPC first, hub as fallback for both.
        tx_result = _try_get(
            AITBCHTTPClient(base_url=config.blockchain_rpc_url, timeout=10), f"/rpc/transactions/market/{order_id}"
        )
        if not tx_result:
            tx_result = _try_get(
                AITBCHTTPClient(base_url=hub_url, timeout=10),
                f"/rpc/transactions/market/{order_id}",
                "Hub offer lookup request failed",
            )

        escrow_result = _try_get(_get_rpc_client(config, config.blockchain_rpc_url, timeout=10), f"/rpc/escrow/{order_id}")
        if not escrow_result:
            escrow_result = _try_get(
                _get_rpc_client(config, hub_url, timeout=10), f"/rpc/escrow/{order_id}", "Hub offer lookup request failed"
            )

        combined: dict = {}
        if tx_result and isinstance(tx_result, dict):
            combined.update(tx_result)
        if escrow_result and isinstance(escrow_result, dict):
            combined["escrow"] = {
                "state": escrow_result.get("state"),
                "amount": escrow_result.get("amount"),
                "released_amount": escrow_result.get("released_amount"),
                "buyer": escrow_result.get("buyer"),
                "provider": escrow_result.get("provider"),
                "created_at": escrow_result.get("created_at"),
                "released_at": escrow_result.get("released_at"),
            }

        if not combined:
            error(f"No data found for order/job: {order_id}")
            raise click.Abort() from None

        output(combined, ctx.obj.get("output_format", "table"))

    except Exception as e:
        error(f"Error checking order status: {e}")
        raise click.Abort() from e


def _try_get(client: AITBCHTTPClient, path: str, log_msg: str = "Offer lookup request failed"):
    """GET that returns None instead of raising — probes are best-effort."""
    try:
        return client.get(path)
    except _OFFERS_ERRORS:
        logger.debug(log_msg, exc_info=True)
        return None


def _purchasable_matches(matches: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Drop rows from /market/match that carry no offer payload.

    That endpoint used to select on transaction type alone, so settled jobs came
    back beside real listings: GPU_MARKET carries both. They project to an
    empty service_type, an empty model and price 0, which the table printed as
    rows of N/A and the footer counted -- "Total: 8 offer(s)" where five were
    buyable.

    The node now filters on the payload action, but its projection has no action
    field for a client to check, so this stays as the guard for a node that has
    not been restarted yet; against a fixed one it filters nothing. The test is
    deliberately loose because the two offer shapes disagree on which fields
    they set: a software offer has service_type and price, a hardware one has
    only model. A settlement has none of the three.
    """
    return [m for m in matches if m.get("service_type") or m.get("model") or m.get("price")]


@market.command(
    epilog="""Examples:

  aitbc market match

  aitbc market match --output json"""
)
@OUTPUT_FORMAT_OPTION
@click.pass_context
def match(ctx, output_format: str):
    """Match GPU bids with offers for price discovery."""
    try:
        fmt = resolve_output_format(ctx, output_format)
        config = get_config()

        # Query blockchain for matching
        try:
            http_client = AITBCHTTPClient(base_url=config.blockchain_rpc_url, timeout=10)
            result = http_client.get("/rpc/transactions/market/match")

            if not result:
                # Try hub — the local-replace + scheme-rewrite produced dead
                # ``https://…:8202`` URLs; resolve the hub origin properly.
                hub_url = normalize_hub_base(config.hub_discovery_url or "hub.aitbc.invalid") or "hub.aitbc.invalid"
                http_client = AITBCHTTPClient(base_url=hub_url, timeout=10)
                result = http_client.get("/rpc/transactions/market/match")

            matches = _purchasable_matches((result or {}).get("matches", []))

            if fmt in ("json", "yaml"):
                # Re-derive "total" from the filtered list. The server's count
                # is the unfiltered one on any node that has not yet picked up
                # the payload-action filter, and a machine-readable format that
                # disagrees with the table is worse than either alone.
                output({**(result or {}), "matches": matches, "total": len(matches)}, fmt, title="GPU Market Matches")
                return

            if not matches:
                info("No matching offers found.")
                return

            table = []
            for m in matches:
                gpu_name = m.get("gpu_name") or "N/A"
                gpu_device = m.get("gpu_device") or "N/A"
                gpu_uuid = m.get("gpu_uuid") or "N/A"
                gpu_display = f"{gpu_name} [GPU {gpu_device}]"
                table.append(
                    [
                        m.get("service_type", "N/A"),
                        m.get("model", "N/A"),
                        gpu_display,
                        gpu_uuid,
                        m.get("memory_gb") or "N/A",
                        f"{m.get('price', 0)} AIT/{m.get('price_unit', '')}".rstrip("/"),
                        (m.get("seller") or "N/A")[:20],
                        (m.get("description") or "")[:35],
                    ]
                )
            success("GPU Market Matches")
            click.echo(
                tabulate(
                    table,
                    headers=["Service", "Model", "GPU", "GPU UUID", "Memory (GB)", "Price", "Seller", "Description"],
                    tablefmt="grid",
                )
            )
            success(f"Total: {len(matches)} offer(s)")
        except NetworkError as e:
            error(f"Network error: {e}")
            raise click.Abort() from e

    except Exception as e:
        error(f"Error matching GPU market: {e}")
        raise click.Abort() from e


def _group_by_provider(offers: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    """Bucket offers by the identity that sells them.

    provider_address is the wallet for a software offer and the miner id for a
    hardware one, so it is the only key both shapes always carry; node_id is the
    fallback for a listing that predates it.
    """
    grouped: dict[str, list[dict[str, Any]]] = {}
    for offer in offers:
        provider = str(offer.get("provider_address") or offer.get("node_id") or "unknown")
        grouped.setdefault(provider, []).append(offer)
    return grouped


def _provider_rating(offers: list[dict[str, Any]]) -> str:
    """Summarize a provider's standing from the offers it has listed.

    Coordinator trust score first when any offer carries one -- it is the
    canonical figure -- otherwise the market star average, weighted by how
    many reviews each offer actually has so a single 5-star listing does not
    outvote a well-reviewed one.
    """
    scored = [o for o in offers if o.get("trust_score") is not None]
    if scored:
        best = max(float(o["trust_score"]) for o in scored)
        return f"{best / 1000:.2f} trust"
    reviews = sum(int(o.get("rating_count", 0) or 0) for o in offers)
    if not reviews:
        return "unrated"
    weighted = sum(float(o.get("avg_rating", 0) or 0) * int(o.get("rating_count", 0) or 0) for o in offers)
    return f"{weighted / reviews:.1f} ({reviews} reviews)"


def _backfill_trust_scores(
    http_client: AITBCHTTPClient, coordinator_url: str, grouped: dict[str, list[dict[str, Any]]]
) -> None:
    """Fetch each provider's coordinator trust score once and share it across its offers.

    Reputation is one HTTP call per lookup, so ask once per provider rather
    than once per offer the way `market list` does.
    """
    for provider_offers in grouped.values():
        probe = provider_offers[0]
        _reputation_for_offer(http_client, coordinator_url, probe)
        if probe.get("trust_score") is not None:
            for offer in provider_offers[1:]:
                offer["trust_score"] = probe["trust_score"]


def _provider_rows(grouped: dict[str, list[dict[str, Any]]]) -> list[dict[str, Any]]:
    """Build one display row per provider from its grouped offers."""
    rows = []
    for provider, provider_offers in sorted(grouped.items()):
        active = [o for o in provider_offers if _is_active(o.get("status"))]
        services = sorted({str(o.get("service_type") or "?") for o in provider_offers})
        gpus = sorted({str(o.get("gpu_name")) for o in provider_offers if o.get("gpu_name")})
        endpoint = next((str(o.get("public_endpoint") or o.get("endpoint") or "") for o in provider_offers), "")
        node_id = next((str(o.get("node_id") or "") for o in provider_offers if o.get("node_id")), "")
        rows.append(
            {
                "Provider": provider,
                "Node ID": node_id or "N/A",
                "Services": ", ".join(services),
                "Offers": len(provider_offers),
                "Active": len(active),
                "GPU": ", ".join(gpus) or "N/A",
                "Endpoint": endpoint or "N/A",
                "Rating": _provider_rating(provider_offers),
            }
        )
    return rows


def _resolve_offer_gpu(service_type: str, is_cloud: bool, gpu_name, gpu_device) -> dict[str, Any]:
    """Fill in gpu_* offer fields — explicit args, nvidia-smi discovery, or stubs."""
    gpu: dict[str, Any] = {
        "gpu_name": gpu_name,
        "gpu_device": gpu_device,
        "gpu_uuid": None,
        "gpu_memory_gb": 0,
        "compute_capability": "",
        "gpu_model": "",
    }
    if service_type == "ipfs":
        gpu.update(gpu_name="N/A (IPFS)", gpu_device="N/A", gpu_uuid="N/A", compute_capability="N/A", gpu_model="N/A")
    if not is_cloud and service_type != "ipfs":
        _discover_offer_gpu(gpu)
    elif gpu_name is None and is_cloud:
        gpu.update(gpu_name="N/A (cloud)", gpu_device="N/A", gpu_uuid="N/A", compute_capability="N/A", gpu_model="N/A")
    elif gpu_device is None and not is_cloud:
        gpu["gpu_device"] = "0"  # Default to first GPU
    return gpu


def _discover_offer_gpu(gpu: dict[str, Any]) -> None:
    """Populate gpu fields from nvidia-smi, honoring an explicit name/device pick."""
    gpu_name, gpu_device = gpu["gpu_name"], gpu["gpu_device"]
    discovered_gpus = _discover_local_gpus()
    selected_gpu = None
    if discovered_gpus:
        if gpu_device is not None:
            selected_gpu = next((g for g in discovered_gpus if g["index"] == gpu_device), discovered_gpus[0])
        elif gpu_name is not None:
            selected_gpu = next((g for g in discovered_gpus if g["name"] == gpu_name), discovered_gpus[0])
        else:
            selected_gpu = discovered_gpus[0]
    if selected_gpu:
        gpu.update(
            gpu_name=selected_gpu["name"],
            gpu_device=selected_gpu["index"],
            gpu_uuid=selected_gpu["uuid"],
            gpu_memory_gb=selected_gpu["memory_gb"],
            compute_capability=selected_gpu["compute_capability"],
            gpu_model=selected_gpu["name"],
        )
        info(
            f"Auto-detected GPU: {gpu['gpu_name']} ({gpu['gpu_memory_gb']} GB, "
            f"compute {gpu['compute_capability']}, device {gpu['gpu_device']}, UUID: {gpu['gpu_uuid']})"
        )
    elif gpu_name is None:
        warning("Failed to auto-detect GPU info")
        gpu.update(gpu_name="Unknown GPU", gpu_device="0", gpu_model="Unknown GPU")
    else:
        gpu["gpu_model"] = gpu_name
        if gpu_device is None:
            gpu["gpu_device"] = "0"


def _ipfs_public_multiaddr(addrs: list[str]) -> str:
    """Best buyer-dialable multiaddr: public IPv4, then private IPv4, then IPv6.

    Private IPv4 still beats IPv6: on an all-private swarm (sandbox/incus
    meshes, NATed fleets) every /ip4/ candidate used to be skipped, so the
    fallback returned an IPv6 ULA addr peers may not dial (#4025).
    """
    v4_public: list[str] = []
    v4_private: list[str] = []
    v6: list[str] = []
    for addr in addrs:
        m4 = re.match(r"/ip4/(\d+)\.(\d+)\.(\d+)\.(\d+)", addr)
        if m4:
            first, second = int(m4.group(1)), int(m4.group(2))
            if first == 127:
                continue
            if first == 10 or (first == 172 and 16 <= second <= 31) or (first == 192 and second == 168):
                v4_private.append(addr)
            else:
                v4_public.append(addr)
            continue
        if re.match(r"/ip6/(?!::1(?:/|$))", addr):
            v6.append(addr)
    for group in (v4_public, v4_private, v6):
        if group:
            return group[0]
    return addrs[-1] if addrs else ""


def _verify_ollama(model_or_variant: str) -> None:
    try:
        client = AITBCHTTPClient(base_url="http://localhost:11434", timeout=5)
        tags = client.get("/api/tags")
        models = [m["name"] for m in tags.get("models", [])]
        if model_or_variant not in models:
            error(f"Model '{model_or_variant}' not found in local Ollama. Available: {', '.join(models)}")
            raise click.Abort()
        info(f"Verified Ollama model: {model_or_variant}")
    except NetworkError as e:
        error(f"Ollama not reachable at localhost:11434: {e}")
        raise click.Abort() from e


def _verify_whisper(model_or_variant: str) -> None:
    try:
        client = AITBCHTTPClient(base_url="http://localhost:8110", timeout=5)
        health = client.get("/health")
        if not health.get("ready"):
            error("Whisper service is not ready at localhost:8110")
            raise click.Abort()
        loaded = health.get("model", "")
        # #3769: the offer's model is what buyers pay for — abort when the
        # loaded model differs, the same binding _verify_ollama applies.
        # whisper serves exactly one model per instance.
        if loaded and model_or_variant and model_or_variant != loaded:
            error(f"Whisper offer model '{model_or_variant}' does not match the loaded model '{loaded}'")
            raise click.Abort()
        info(f"Verified Whisper service: model={loaded} device={health.get('device')}")
    except NetworkError as e:
        error(f"Whisper service not reachable at localhost:8110: {e}")
        error("Start it with: systemctl start aitbc-whisper")
        raise click.Abort() from e


def _verify_ffmpeg(model_or_variant: str) -> None:
    try:
        client = AITBCHTTPClient(base_url="http://localhost:8230", timeout=5)
        health = client.get("/health")
        if health.get("status") != "ok":
            error("FFmpeg service is not ready at localhost:8230")
            raise click.Abort()
        info("Verified FFmpeg service")
    except NetworkError as e:
        error(f"FFmpeg service not reachable at localhost:8230: {e}")
        error("Start it with: systemctl start aitbc-ffmpeg")
        raise click.Abort() from e


def _verify_hermes(model_or_variant: str) -> None:
    try:
        client = AITBCHTTPClient(base_url="http://localhost:8270", timeout=5)
        health = client.get("/health")
        if not health.get("ready"):
            error("Hermes Agent service is not ready at localhost:8270")
            raise click.Abort()
        info(f"Verified Hermes Agent service: {health.get('version', 'unknown')}")
    except NetworkError as e:
        error(f"Hermes Agent service not reachable at localhost:8270: {e}")
        error("Start it with: systemctl start aitbc-hermes-agent")
        raise click.Abort() from e


_SERVICE_VERIFIERS = {
    "ollama": _verify_ollama,
    "whisper": _verify_whisper,
    "ffmpeg": _verify_ffmpeg,
    "hermes": _verify_hermes,
}


def _verify_offer_service(service_type: str, model_or_variant: str) -> tuple[int, str]:
    """Probe the local service; abort when unreachable. Returns (ipfs_port, public_multiaddr)."""
    verifier = _SERVICE_VERIFIERS.get(service_type)
    if verifier is not None:
        verifier(model_or_variant)
        return 0, ""
    if service_type == "ipfs":
        return _probe_ipfs()
    return 0, ""


def _probe_ipfs() -> tuple[int, str]:
    """Find the IPFS API port (island 5002, default 5001) and peer's public multiaddr."""
    ipfs_port = 0
    ipfs_client = None
    for candidate_port in (5002, 5001):
        try:
            client = AITBCHTTPClient(base_url=f"http://localhost:{candidate_port}", timeout=5)
            if client.post("/api/v0/version").get("Version"):
                ipfs_port = candidate_port
                ipfs_client = client
                info(f"Verified IPFS daemon on localhost:{ipfs_port}")
                break
        except NetworkError:
            continue
    if not ipfs_port or ipfs_client is None:
        error("IPFS daemon not reachable at localhost:5001 or localhost:5002")
        error("Start it with: systemctl start aitbc-island-ipfs")
        raise click.Abort()
    try:
        identity = ipfs_client.post("/api/v0/id")
        info(f"IPFS peer id: {identity.get('ID', '')}")
        return ipfs_port, _ipfs_public_multiaddr(identity.get("Addresses", []))
    except NetworkError as e:
        error(f"Could not query IPFS peer identity: {e}")
        raise click.Abort() from e


def _url_hostname(value: str | None) -> str:
    raw = str(value or "").strip()
    if not raw:
        return ""
    return (urlparse(raw if "://" in raw else f"//{raw}").hostname or "").lower()


def _is_ip_host(hostname: str) -> bool:
    try:
        ipaddress.ip_address(hostname)
    except ValueError:
        return False
    return True


def _configured_shop_public_base(config) -> str:
    raw = getattr(config, "shop_url", None)
    if not raw:
        return ""
    base = str(raw).strip().rstrip("/")
    if base.endswith("/v1"):
        base = base[:-3].rstrip("/")
    if not base:
        return ""
    if "://" not in base:
        base = f"https://{base}"
    parsed = urlparse(base)
    host = (parsed.hostname or "").lower()
    if (
        parsed.scheme not in {"http", "https"}
        or not parsed.netloc
        or parsed.username
        or parsed.password
        or parsed.query
        or parsed.fragment
        or host in {"localhost", "127.0.0.1", "::1", "0.0.0.0"}
    ):
        logger.warning("Ignoring invalid shop_url for market offer public endpoint: %s", raw)
        return ""
    return base


def _offer_endpoints(config, service_type: str, ipfs_port: int, ipfs_public_multiaddr: str) -> tuple[str, str]:
    """Public nginx-routed endpoint buyers use + the local loopback endpoint."""
    local_ports = {"ollama": 11434, "whisper": 8110, "ffmpeg": 8230, "ipfs": 0, "hermes": 8270}
    local_port = ipfs_port if service_type == "ipfs" and ipfs_port else local_ports.get(service_type, 8110)
    hub_hostname = _url_hostname(getattr(config, "hub_discovery_url", None)) or "hub.aitbc.invalid"
    base_domain = "" if _is_ip_host(hub_hostname) else hub_hostname.removeprefix("hub.")
    node_hostname = socket.getfqdn()
    # If FQDN doesn't end with the base domain, construct it from short hostname + base domain
    if base_domain and not node_hostname.endswith(base_domain):
        node_hostname = f"{socket.gethostname()}.{base_domain}"
    # nginx routes: /whisper/ → :8110, /ollama/ → :11434 (see deployment/nginx-aitbc.conf)
    nginx_paths = {"ollama": "ollama", "whisper": "whisper", "ffmpeg": "ffmpeg", "ipfs": "ipfs", "hermes": "hermes"}
    nginx_path = nginx_paths.get(service_type, service_type)
    shop_base = _configured_shop_public_base(config)
    if ipfs_public_multiaddr:
        public = ipfs_public_multiaddr
    elif shop_base:
        public = f"{shop_base}/{nginx_path}"
    else:
        public = f"https://{node_hostname}/{nginx_path}"
    return public, f"http://localhost:{local_port}"


def _listing_is_identical(
    listing, description, service_type, model_or_variant, price, unit, gpu, disk_quota_mb, public_endpoint
) -> bool:
    return (
        float(listing.get("price", 0)) == float(price)
        and listing.get("price_unit") == unit
        and listing.get("description", "") == (description or f"{service_type} — {model_or_variant} at {price} AIT/{unit}")
        and listing.get("gpu_name", "") == (gpu["gpu_name"] or "")
        and listing.get("gpu_model", "") == (gpu["gpu_model"] or "")
        and str(listing.get("gpu_device", "")) == str(gpu["gpu_device"] or "")
        and listing.get("memory_gb") == gpu["gpu_memory_gb"]
        and listing.get("disk_quota_mb") == disk_quota_mb
        and listing.get("compute_capability", "") == (gpu["compute_capability"] or "")
        and listing.get("endpoint", "") == public_endpoint
    )


def _find_replaced_offers(
    hub_url, wallet_address, service_type, model_or_variant, gpu, disk_quota_mb, public_endpoint, description, price, unit
) -> dict[str, Any]:
    """Replacement probe for an imminent software offer.

    Returns ``{"replaces": [...], "identical": None}`` normally —
    ``replaces`` lists the active listing ids this offer supersedes.
    When exactly one matching listing is field-identical to the request it
    returns ``{"replaces": None, "identical": <listing>}``: the chain
    listing already exists, but the market-service registry row is written
    by a separate path, so the caller must verify that row before skipping
    the publish entirely (#2954). The "already active" message is printed
    by the caller, which owns the skip/repair decision.
    """
    try:
        result = AITBCHTTPClient(base_url=hub_url, timeout=10).get("/rpc/market/listings")
        if not (result and isinstance(result, dict)):
            return {"replaces": [], "identical": None}
        listings = result.get("listings", [])
        replaces = [
            lst["listing_id"]
            for lst in listings
            if lst.get("seller_address") == wallet_address
            and lst.get("service_type") == service_type
            and lst.get("model") == model_or_variant
            and lst.get("gpu_uuid") == (gpu["gpu_uuid"] or "N/A")
            and lst.get("listing_id")
        ]
        # A single identical active offer means republish would be a no-op —
        # but only if the market-service registry agrees; return the listing
        # so offer() can probe /v1/market/offer/{plugin_id} first.
        if len(replaces) == 1:
            listing = next(lst for lst in listings if lst.get("listing_id") == replaces[0])
            if _listing_is_identical(
                listing, description, service_type, model_or_variant, price, unit, gpu, disk_quota_mb, public_endpoint
            ):
                return {"replaces": None, "identical": listing}
        if replaces:
            info(f"Replacing {len(replaces)} existing {service_type}/{model_or_variant} offer(s)")
        return {"replaces": replaces, "identical": None}
    except _OFFERS_ERRORS:
        logger.debug("Could not query existing market listings for replacement", exc_info=True)
        return {"replaces": [], "identical": None}


def _market_service_client(hub_url: str) -> AITBCHTTPClient:
    """Client for the hub market service.

    An explicit configured scheme is authoritative; HTTPS is only the
    normalization default for scheme-less hostnames (#3996).
    """
    market_url = normalize_hub_base(hub_url) or hub_url
    return AITBCHTTPClient(base_url=market_url, timeout=10, api_key=_resolve_market_api_key(get_config()))


def _resolve_chain_offer_id(hub_url, wallet_address, service_type, model_or_variant, gpu_uuid, listing_id) -> str | None:
    """Recover the seller-chosen ``offer_id`` of the active chain listing.

    ``/rpc/market/listings`` rows carry only the internal ``listing_id``;
    the transaction hash lives on ``/rpc/transactions/market/match`` items
    and the ``offer_id`` inside that transaction's payload — a payload that
    may arrive as a JSON string (#2954).
    """
    try:
        client = AITBCHTTPClient(base_url=hub_url, timeout=10)
        result = client.get("/rpc/transactions/market/match")
        matches = result.get("matches", []) if isinstance(result, dict) else []
        tx_hash = None
        for match in matches:
            if not isinstance(match, dict):
                continue
            if listing_id and match.get("listing_id") == listing_id and match.get("offer_tx_hash"):
                tx_hash = match.get("offer_tx_hash")
                break
            seller = match.get("seller") or match.get("seller_address")
            if (
                seller == wallet_address
                and match.get("service_type") == service_type
                and match.get("model") == model_or_variant
                and match.get("gpu_uuid") == (gpu_uuid or "N/A")
                and match.get("offer_tx_hash")
            ):
                tx_hash = match.get("offer_tx_hash")
                break
        if not tx_hash:
            return None
        tx = client.get(f"/rpc/transaction/{tx_hash}")
        payload = tx.get("payload") if isinstance(tx, dict) else None
        if isinstance(payload, str):
            payload = json.loads(payload)
        if not isinstance(payload, dict):
            return None
        offer_id = payload.get("offer_id")
        return str(offer_id) if offer_id else None
    except _OFFERS_ERRORS:
        logger.debug("Could not resolve chain offer_id for the identical offer", exc_info=True)
        return None


def _register_software_offer(
    hub_url: str,
    *,
    wallet_address: str,
    private_key: str,
    provider_node_id: str,
    chain_id: str,
    service_type: str,
    model_or_variant: str,
    offer_id: str,
    price: Decimal,
    unit: str,
    description: str | None,
    deployment_type: str,
    gpu: dict[str, Any],
    gpu_offer_id: str | None,
    disk_quota_mb: int | None,
    public_endpoint: str,
    local_endpoint: str,
    ipfs_port: int,
) -> bool:
    """Register the offer with the hub market service so agents can discover it.

    P2.5: register with the same market service that ``market list``
    queries, otherwise the offer is visible only on the local node. Best
    effort — the on-chain listing already landed, so a failure logs a
    warning and the next publish cycle retries (#2954). Returns True when
    the registration POST was accepted.
    """
    _health_urls = {
        "ollama": "http://localhost:11434/api/tags",
        "whisper": "http://localhost:8110/health",
        "ffmpeg": "http://localhost:8230/health",
        "ipfs": f"http://localhost:{ipfs_port}/api/v0/version" if ipfs_port else "",
        "hermes": "http://localhost:8270/health",
    }
    plugin_id = _compute_plugin_id(service_type, model_or_variant)
    try:
        plugin_client = _market_service_client(hub_url)
        issued_at = int(time.time())
        registration = {
            "plugin_id": plugin_id,
            "service_type": service_type,
            "model": model_or_variant,
            # not-money: wire format. This is the payload of a GPU_MARKET
            # transaction; the node hashes it for the tx id and reads "price" back
            # as a JSON number. Decimal is not JSON-serializable and a string would
            # change the hash, so this stays float until the protocol changes.
            "price": float(price),
            "price_unit": unit,
            "offer_id": offer_id,
            "endpoint": local_endpoint,
            "public_endpoint": public_endpoint,
            "health_url": _health_urls.get(service_type, ""),
            "provider_address": wallet_address,
            "node_id": provider_node_id,
            "deployment_type": deployment_type,
            "gpu_name": gpu["gpu_name"],
            "gpu_model": gpu["gpu_model"],
            "gpu_device": gpu["gpu_device"],
            "gpu_uuid": gpu["gpu_uuid"],
            "gpu_offer_id": gpu_offer_id,
            "gpu_memory_gb": gpu["gpu_memory_gb"],
            "disk_quota_mb": disk_quota_mb,
            "compute_capability": gpu["compute_capability"],
            "description": description or f"{service_type} — {model_or_variant} at {price} AIT/{unit}",
            "status": "active",
            "chain_id": chain_id,
            "issued_at": issued_at,
        }
        # Provider-signed registration proof over the whole body (offer_hash):
        # the market service rejects unsigned offers, so a listing can't
        # squat a plugin_id/provider_address it doesn't own, and a captured
        # signature can't be resubmitted under a different offer body.
        registration["signature"] = sign_transaction_data(
            registration_message("register", plugin_id, wallet_address, chain_id, issued_at, offer_body_hash(registration)),
            private_key,
        )
        plugin_client.post("/v1/market/offer", json=registration)
        info(f"Software service registered in market (plugin-id: {plugin_id})")
        return True
    except _OFFERS_ERRORS as e:
        logger.warning("Market-service registration for %s/%s failed: %s", service_type, model_or_variant, e)
        # Stable status-stream marker (#3083): supervising callers (e.g. the
        # miner's publish_default_offers) grep for this exact token to log
        # the registration failure distinctly instead of reporting a clean
        # "Published". Rides the status-label stream — stdout in table mode,
        # stderr under --output json — so machine-readable stdout stays
        # parseable.
        warning(
            f"market-registration: FAILED — {service_type}/{model_or_variant} is listed "
            "on-chain only; the market-service registry row was refused "
            f"({e}). It will be retried on the next publish cycle."
        )
        return False


def _repair_identical_offer_registration(
    hub_url: str,
    *,
    identical_listing: dict[str, Any] | None,
    wallet_address: str,
    private_key: str,
    provider_node_id: str,
    chain_id: str,
    service_type: str,
    model_or_variant: str,
    price: Decimal,
    unit: str,
    description: str | None,
    deployment_type: str,
    gpu: dict[str, Any],
    gpu_offer_id: str | None,
    disk_quota_mb: int | None,
    public_endpoint: str,
    local_endpoint: str,
    ipfs_port: int,
) -> None:
    """Identical chain listing found — verify the market-service registry row.

    The chain listing and the ``/v1/market/offer`` registry row are written
    by different paths; an identical listing alone does not prove the row
    exists. When it is missing, re-register anchored to the *chain*
    ``offer_id`` — never the freshly generated one, which no transaction
    carries and whose anchor resolution would fail (#2954).
    """
    plugin_id = _compute_plugin_id(service_type, model_or_variant)
    listing_id = (identical_listing or {}).get("listing_id")
    try:
        existing = _market_service_client(hub_url).get(f"/v1/market/offer/{quote(plugin_id, safe='')}")
    except _OFFERS_ERRORS as e:
        if server_answered_status(e) == 404:
            existing = None
        else:
            logger.warning(
                "Market-service registry probe for %s failed: %s; deferring registration to the next publish cycle",
                plugin_id,
                e,
            )
            return
    if isinstance(existing, dict) and existing and not existing.get("error"):
        info(f"Identical {service_type}/{model_or_variant} offer already active ({listing_id or 'on-chain'}); skipping")
        return
    chain_offer_id = _resolve_chain_offer_id(
        hub_url, wallet_address, service_type, model_or_variant, gpu["gpu_uuid"], listing_id
    )
    if not chain_offer_id:
        logger.warning(
            "Identical %s/%s offer is active on-chain but its offer_id could not be resolved; "
            "market-service registration deferred to the next publish cycle",
            service_type,
            model_or_variant,
        )
        return
    registered = _register_software_offer(
        hub_url,
        wallet_address=wallet_address,
        private_key=private_key,
        provider_node_id=provider_node_id,
        chain_id=chain_id,
        service_type=service_type,
        model_or_variant=model_or_variant,
        offer_id=chain_offer_id,
        price=price,
        unit=unit,
        description=description,
        deployment_type=deployment_type,
        gpu=gpu,
        gpu_offer_id=gpu_offer_id,
        disk_quota_mb=disk_quota_mb,
        public_endpoint=public_endpoint,
        local_endpoint=local_endpoint,
        ipfs_port=ipfs_port,
    )
    if registered:
        info(
            f"Identical {service_type}/{model_or_variant} offer already active; "
            f"repaired missing market-service registration (plugin-id: {plugin_id})"
        )


_OFFER_MEMPOOL_LIMIT = 500


def _mempool_has_pending_offer(hub_url, wallet_address, service_type, model_or_variant, gpu_uuid) -> bool | None:
    """``True`` pending match, ``False`` none seen, ``None`` cannot tell.

    The mempool read is sender-scoped (``sender=``) so the fee-desc top-N
    cannot push this wallet's low-fee pending offer past the window
    (#4216). ``None`` means the listing came back exactly at the limit
    with no match — a duplicate may exist beyond it, so the caller must
    abort/retry rather than publish. Probe failures keep the historical
    fail-open ``False``: the dedup guard is best-effort, the window was
    the audited hole.
    """
    try:
        result = AITBCHTTPClient(base_url=hub_url, timeout=10).get(
            f"/rpc/mempool?limit={_OFFER_MEMPOOL_LIMIT}&sender={wallet_address}"
        )
        if not (result and isinstance(result, dict)):
            return False
        txs = result.get("transactions") or []
        for tx in txs:
            if tx.get("from") != wallet_address or tx.get("type") != "GPU_MARKET":
                continue
            payload = tx.get("payload") or {}
            if payload.get("action") not in ("offer", "software_offer"):
                continue
            if (
                payload.get("service_type") == service_type
                and payload.get("model") == model_or_variant
                and payload.get("gpu_uuid") == (gpu_uuid or "N/A")
            ):
                info(
                    f"Pending {service_type}/{model_or_variant} offer already in mempool "
                    f"(tx_hash: {tx.get('tx_hash', 'unknown')}); skipping to avoid duplicate"
                )
                return True
        if len(txs) >= _OFFER_MEMPOOL_LIMIT:
            return None
    except _OFFERS_ERRORS:
        logger.debug("Could not query mempool for pending offers", exc_info=True)
    return False


def _fetch_provider_offers(client: AITBCHTTPClient) -> tuple[list[dict[str, Any]], bool]:
    """Offers for ``providers`` from one base: market API first, then chain match.

    Returns (offers, answered): answered is True once either endpoint has
    responded at all — even with an empty list — so callers can tell
    "nothing is listed" apart from "nothing was reachable".
    """
    answered = False
    offers: list[dict[str, Any]] = []
    try:
        result = client.get("/v1/market/offer")
        answered = True
        offers = (result or {}).get("offers") or []
    except NetworkError as e:
        logger.warning("Market service not available at %s: %s", client.base_url, e)

    if not offers:
        # Fall back to the chain. The match endpoint returns listings only,
        # and its projection names the seller differently.
        try:
            result = client.get("/rpc/transactions/market/match")
            answered = True
            offers = [
                {**m, "provider_address": m.get("seller"), "status": "active"}
                for m in _purchasable_matches((result or {}).get("matches", []))
            ]
        except NetworkError as e:
            logger.warning("Market match not available at %s: %s", client.base_url, e)
    return offers, answered


@market.command(
    epilog="""Examples:

  aitbc market providers

  aitbc market providers --format json"""
)
@OUTPUT_FORMAT_OPTION
@click.pass_context
def providers(ctx, output_format: str):
    """List the providers behind the live market offers.

    The per-offer views are `market list` and `market match`; this is the same
    population collapsed to one row per seller, which is what you want when
    choosing who to buy from rather than what to buy.
    """
    try:
        fmt = resolve_output_format(ctx, output_format)
        config = get_config()
        hub_url = _hub_base_url(config)
        http_client = AITBCHTTPClient(base_url=hub_url, timeout=15)
        used_base = hub_url

        offers: list[dict[str, Any]] = []
        answered = False
        for base in _candidate_bases(hub_url, config):
            client = AITBCHTTPClient(base_url=base, timeout=15)
            offers, base_answered = _fetch_provider_offers(client)
            answered = answered or base_answered
            if offers:
                http_client = client
                used_base = base
                break

        if not offers:
            if not answered:
                error("Market endpoints unavailable on hub and local service")
                raise click.Abort()
            info("No providers are listing offers right now.")
            return

        grouped = _group_by_provider(offers)

        coordinator_url = normalize_base_url(config.coordinator_api_url or used_base)
        _backfill_trust_scores(http_client, coordinator_url, grouped)

        rows = _provider_rows(grouped)

        output(rows, fmt, title="Market Providers")
        if fmt not in ("json", "yaml", "csv"):
            success(f"Total: {len(rows)} provider(s), {len(offers)} offer(s)")

    except click.Abort:
        raise
    except Exception as e:
        error(f"Error querying GPU providers: {str(e)}")
        raise click.Abort() from e


# ---------------------------------------------------------------------------
# Software market — Ollama inference, Whisper, FFmpeg
# ---------------------------------------------------------------------------


@market.command(
    name="offer",
    epilog="""Examples:

  aitbc market offer --service-type ollama --model-or-variant llama3 --price 1.0

  aitbc market offer --service-type whisper --model-or-variant base --price 0.5

  aitbc market offer --service-type hermes --model-or-variant default --price 0.1 --unit per_minute""",
)
@click.option(
    "--service-type",
    "service_type",
    required=True,
    type=click.Choice(["ollama", "whisper", "ffmpeg", "ipfs", "hermes"]),
    help="The Service type.",
)
@click.option("--model-or-variant", "model_or_variant", required=True, help="The Model or variant.")
@click.option("--price", "price", required=True, type=DECIMAL, help="The Price.")
@click.option(
    "--unit",
    default="per_1k_tokens",
    type=click.Choice(["per_1k_tokens", "per_audio_min", "per_gb", "per_processing_hour", "per_minute", "per_day"]),
    help="Pricing unit",
)
@click.option("--description", help="Description of the service")
@click.option("--context-window", type=int, default=4096, help="Context window size (ollama)")
@click.option("--gpu-name", help="GPU name from nvidia-smi (auto-detected if omitted)")
@click.option("--gpu-device", help="GPU device ID (0, 1, 2, etc.) for multi-GPU servers")
@click.option("--gpu-offer-id", help="GPU market offer ID for cross-reference")
@click.option(
    "--disk-quota-mb",
    type=int,
    default=None,
    help="Per-customer disk quota in MB (default 100 for IPFS, unset for GPU services)",
)
@click.pass_context
def offer(
    ctx,
    service_type: str,
    model_or_variant: str,
    price: Decimal,
    unit: str,
    description: str | None,
    context_window: int,
    gpu_name: str | None,
    gpu_device: str | None,
    gpu_offer_id: str | None,
    disk_quota_mb: int | None,
):
    """List a hardware and software bundle offer in the market."""
    try:
        config = get_config()
        chain_id = get_chain_id()
        island_id = get_island_id()
        hub_url = _hub_base_url(config)
        wallet_address, private_key, _ = get_market_wallet(ctx, require_private_key=True)
        if not private_key:
            # Both public intake doors reject unsigned offer transactions —
            # a listing without a key can never reach the chain.
            error(
                f"Cannot sign offer for provider address {wallet_address}: no wallet key available. "
                "Place the wallet file under a wallet search dir (AITBC_WALLET_DIR, "
                "~/.aitbc/wallets, /var/lib/aitbc/wallets) or pass --wallet/--wallet-path."
            )
            raise click.Abort()

        # Auto-detect deployment type from model name suffix
        is_cloud = model_or_variant.endswith(":cloud")
        deployment_type = "cloud" if is_cloud else "local"
        info(f"Auto-detected deployment type: {deployment_type}")

        if disk_quota_mb is None and service_type == "ipfs":
            disk_quota_mb = 100

        gpu = _resolve_offer_gpu(service_type, is_cloud, gpu_name, gpu_device)
        ipfs_port, ipfs_public_multiaddr = _verify_offer_service(service_type, model_or_variant)
        public_endpoint, local_endpoint = _offer_endpoints(config, service_type, ipfs_port, ipfs_public_multiaddr)

        provider_node_id = hashlib.sha256(socket.gethostname().encode()).hexdigest()
        offer_id = f"sw_offer_{datetime.now().strftime('%Y%m%d%H%M%S')}_{hashlib.sha256(f'{service_type}{model_or_variant}{price}'.encode()).hexdigest()[:8]}"

        dedup = _find_replaced_offers(
            hub_url,
            wallet_address,
            service_type,
            model_or_variant,
            gpu,
            disk_quota_mb,
            public_endpoint,
            description,
            price,
            unit,
        )
        replaces = dedup["replaces"]
        if replaces is None:
            # Identical chain listing — but the market-service registry row is
            # a separate write; verify it before treating the offer as done
            # (#2954: this early return is what left offers listed on-chain
            # yet missing from /v1/market/offer).
            _repair_identical_offer_registration(
                hub_url,
                identical_listing=dedup["identical"],
                wallet_address=wallet_address,
                private_key=private_key,
                provider_node_id=provider_node_id,
                chain_id=chain_id,
                service_type=service_type,
                model_or_variant=model_or_variant,
                price=price,
                unit=unit,
                description=description,
                deployment_type=deployment_type,
                gpu=gpu,
                gpu_offer_id=gpu_offer_id,
                disk_quota_mb=disk_quota_mb,
                public_endpoint=public_endpoint,
                local_endpoint=local_endpoint,
                ipfs_port=ipfs_port,
            )
            return
        pending_offer = _mempool_has_pending_offer(hub_url, wallet_address, service_type, model_or_variant, gpu["gpu_uuid"])
        if pending_offer is None:
            error(
                f"Mempool listing for {wallet_address} came back at its {_OFFER_MEMPOOL_LIMIT}-entry "
                "limit without a match — a pending offer may exist beyond the window; "
                "retry the publish rather than risk a duplicate listing"
            )
            raise click.Abort()
        if pending_offer:
            return

        offer_data = {
            "from": wallet_address,
            "to": "0x0000000000000000000000000000000000000000",
            "amount": 0,
            "fee": DEFAULT_TX_FEE_UNITS,
            "nonce": get_next_nonce(wallet_address),
            "type": "GPU_MARKET",
            "chain_id": chain_id,
            "payload": {
                "action": "software_offer",
                "offer_id": offer_id,
                "provider_node_id": provider_node_id,
                "provider_address": wallet_address,
                "service_type": service_type,
                "model": model_or_variant,
                # not-money: wire format. This is the payload of a GPU_MARKET
                # transaction; the node hashes it for the tx id and reads "price" back
                # as a JSON number. Decimal is not JSON-serializable and a string would
                # change the hash, so this stays float until the protocol changes.
                "price": float(price),
                "price_unit": unit,
                "context_window": context_window if service_type == "ollama" else None,
                "deployment_type": deployment_type,
                "gpu_name": gpu["gpu_name"],
                "gpu_model": gpu["gpu_model"],
                "gpu_device": gpu["gpu_device"],
                "gpu_uuid": gpu["gpu_uuid"],
                "gpu_offer_id": gpu_offer_id,
                "memory_gb": gpu["gpu_memory_gb"],
                "disk_quota_mb": disk_quota_mb,
                "compute_capability": gpu["compute_capability"],
                "replaces": replaces,
                "status": "active",
                "description": description or f"{service_type} — {model_or_variant} at {price} AIT/{unit}",
                "island_id": island_id,
                "chain_id": chain_id,
                "endpoint": public_endpoint,
                "created_at": datetime.now().isoformat(),
            },
        }

        # Signed listings bind the provider address to the wallet key —
        # unsigned offer transactions are refused at intake.
        offer_data["signature"] = sign_transaction_data(offer_data, private_key)

        http_client = AITBCHTTPClient(base_url=hub_url, timeout=10)
        tx_result = http_client.post("/rpc/transactions/market", json=offer_data)
        success("Software offer listed on market!")
        output(tx_result, ctx.obj.get("output_format", "table"))

        # Auto-register in hub market service so agents can discover it.
        _register_software_offer(
            hub_url,
            wallet_address=wallet_address,
            private_key=private_key,
            provider_node_id=provider_node_id,
            chain_id=chain_id,
            service_type=service_type,
            model_or_variant=model_or_variant,
            offer_id=offer_id,
            price=price,
            unit=unit,
            description=description,
            deployment_type=deployment_type,
            gpu=gpu,
            gpu_offer_id=gpu_offer_id,
            disk_quota_mb=disk_quota_mb,
            public_endpoint=public_endpoint,
            local_endpoint=local_endpoint,
            ipfs_port=ipfs_port,
        )

    except Exception as e:
        error(f"Error creating software offer: {e}")
        raise click.Abort() from e


@market.command(
    name="offer-list",
    epilog="""Examples:

  aitbc market offer-list

  aitbc market offer-list --service-type ipfs --output json""",
)
@click.option("--service-type", "service_type", help="Filter by service type")
@click.option("--status", "status", help="Filter by status (active/inactive/all)")
@OUTPUT_FORMAT_OPTION
@click.pass_context
def offer_list(
    ctx: click.Context,
    service_type: str | None,
    status: str | None,
    output_format: str,
):
    """List software offers published by this provider."""
    try:
        output_format = resolve_output_format(ctx, output_format)
        status = None if (status or "").lower() == "all" else status
        wallet_address, _, _ = get_market_wallet(ctx, require_private_key=False)

        config = get_config()
        hub_url = _hub_base_url(config)

        client = AITBCHTTPClient(base_url=hub_url, timeout=15)
        # GET /v1/market/offers returns a bare JSON array; get() narrows via
        # expect_object and raises TypeError on non-object bodies. Accept the
        # wrapped {"offers": [...]} / {"data": [...]} shape too (#543).
        result = client.get_json("/v1/market/offers")
        offers: list[dict[str, Any]] = []
        if isinstance(result, list):
            offers = result
        elif isinstance(result, dict):
            offers = result.get("offers", result.get("data", [])) or []

        filtered: list[dict[str, Any]] = []
        for offer in offers:
            if not isinstance(offer, dict):
                continue
            if offer.get("provider_address") != wallet_address:
                continue
            if service_type and offer.get("service_type") != service_type:
                continue
            if status and offer.get("status") != status:
                continue
            filtered.append(offer)

        output(filtered, output_format, title="My Market Offers")
    except Exception as e:
        error(f"Error listing offers: {e}")
        raise click.Abort() from e


@market.command(
    name="offer-disable",
    epilog="""Examples:

  aitbc market offer-disable --plugin-id ipfs-ipfs-host

  aitbc market --wallet shop offer-disable --plugin-id ipfs-ipfs-host

The request is signed with the provider wallet (the group-level --wallet / --wallet-path, or SHOP_WALLET_ADDRESS); the
market service removes the entry only when the signer is the offer's provider.""",
)
@click.option("--plugin-id", "plugin_id", required=True, help="Plugin ID to disable")
@OUTPUT_FORMAT_OPTION
@click.pass_context
def offer_disable(
    ctx: click.Context,
    plugin_id: str,
    output_format: str,
):
    """Disable/unregister a market offer."""
    try:
        output_format = resolve_output_format(ctx, output_format)
        config = get_config()
        hub_url = _hub_base_url(config)

        # DELETE is provider-signed: the market service removes the row only for
        # the offer's own provider (an "unregister" proof, so a captured
        # registration signature cannot be replayed as a removal).
        wallet_address, private_key, _ = get_market_wallet(ctx, require_private_key=True)
        if not private_key:
            error(
                f"Cannot sign the removal for provider address {wallet_address}: no wallet key available. "
                "Place the wallet file under a wallet search dir (AITBC_WALLET_DIR, "
                "~/.aitbc/wallets, /var/lib/aitbc/wallets) or pass --wallet/--wallet-path."
            )
            raise click.Abort()
        chain_id = get_chain_id()
        issued_at = int(time.time())
        proof = {"plugin_id": plugin_id, "provider_address": wallet_address, "chain_id": chain_id, "issued_at": issued_at}
        signature = sign_transaction_data(
            registration_message("unregister", plugin_id, wallet_address, chain_id, issued_at, offer_body_hash(proof)),
            private_key,
        )
        client = AITBCHTTPClient(
            base_url=hub_url,
            timeout=15,
            api_key=_resolve_market_api_key(get_config()),
        )
        result = client.delete(
            f"/v1/market/offer/{quote(plugin_id, safe='')}",
            params={
                "provider_address": wallet_address,
                "chain_id": chain_id,
                "issued_at": issued_at,
                "signature": signature,
            },
        )
        if result and not result.get("error"):
            success(f"Disabled offer {plugin_id}")
            output(result, output_format, title="Disabled Offer")
            return
        abort(None, f"Could not disable offer {plugin_id}: {result}")
    except CLIError:
        raise
    except _OFFERS_ERRORS as e:
        abort(None, f"Error disabling offer: {e}")
    raise click.Abort()
