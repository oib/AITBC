"""Trade CLI commands (v0.8.0 §B7).

Provides commands for inter-chain trading operations:
- ``trade create`` — create an inter-chain trade
- ``trade list`` — list inter-chain trades
- ``trade chains`` — list registered chains
- ``trade get`` — get trade details
- ``trade status`` — get trade status
- ``trade register-chain`` — register a new chain
- ``trade health`` — check chain health
- ``trade history`` — view cross-chain trade history
- ``trade match`` — attempt to match a trade
- ``trade match-all`` — match all pending trades

These commands talk to the trading service REST API (port 8104).
"""

import builtins

import click
import httpx

from aitbc.exceptions import AITBCError

from ..utils import output, resolve_output_format, success
from ..utils.http_client import (
    AITBCHTTPClient,
    NetworkError,
    RETIRED_SURFACE_MESSAGE,
    get_logger,
    retired_surface_message,
)
from ..utils.error_handling import CLIError, abort

logger = get_logger(__name__)

# Expected failure surface for the trading-service command handlers:
# filesystem/JSON, data-shape, runtime and both error hierarchies.
# RuntimeError covers generic runtime failures; abort() raises CLIError
# (already listed), preserving the previous re-abort behaviour.
# BaseExceptions still propagate (#1864).
_OPS_ERRORS = (
    OSError,
    ValueError,
    KeyError,
    TypeError,
    AttributeError,
    RuntimeError,
    CLIError,
    AITBCError,
    httpx.HTTPError,
)

TRADING_SERVICE_URL = "http://localhost:8104"


def _trading_api_key() -> str | None:
    """Trading API key: group-level ``--api-key`` wins over config/env."""
    ctx = click.get_current_context(silent=True)
    override = (ctx.obj or {}).get("trade_api_key") if ctx is not None else None
    if override:
        return str(override)
    from ..config import get_config

    config = (ctx.obj or {}).get("config") if ctx is not None else None
    config = config or get_config()
    key = config.trading_api_key
    return str(key.get_secret_value()) if key else None


def _get_client(url: str | None = None) -> AITBCHTTPClient:
    """Create an HTTP client for the trading service."""
    from ..config import get_config

    ctx = click.get_current_context(silent=True)
    config = (ctx.obj or {}).get("config") if ctx is not None else None
    config = config or get_config()
    key = _trading_api_key()
    if not key:
        raise click.UsageError(
            "Trading API key required: pass --api-key or set TRADING_API_KEY in the environment "
            "or a readable /etc/aitbc/aitbc-trading.env"
        )
    return AITBCHTTPClient(
        base_url=url or config.trading_service_url or TRADING_SERVICE_URL,
        timeout=30,
        headers={"X-Trading-Api-Key": key},
    )


def _resolve_rpc_api_key(api_key: str | None) -> str:
    """Resolve the blockchain RPC API key for gated settlement routes.

    Order: explicit --api-key flag → CLI config / BLOCKCHAIN_RPC_API_KEY env.
    The settlement router requires X-API-Key; fail with a clear message rather
    than surfacing a bare 403.
    """
    from ..config import get_config

    key = api_key or get_config().blockchain_rpc_api_key
    if not key:
        raise click.UsageError("Blockchain RPC API key required: pass --api-key or export BLOCKCHAIN_RPC_API_KEY")
    return key


@click.group(
    epilog="""Examples:

  aitbc trade list

  aitbc trade --api-key "$TRADING_API_KEY" create --source-chain ait-mainnet --dest-chain ait-side --sender 0x... --recipient 0x... --amount 100"""
)
@click.option(
    "--api-key",
    "api_key",
    default=None,
    help="Trading API key for this invocation (default: TRADING_API_KEY env / config). "
    "Place before the subcommand: aitbc trade --api-key KEY list",
)
@click.pass_context
def trade(ctx, api_key):
    """Create, list, and inspect inter-chain trading operations.

    HTLC escrow settlement (lock-escrow/settle/refund) is retired (#2385);
    settlement-status remains read-only.
    """
    if api_key is not None:
        ctx.ensure_object(dict)
        ctx.obj["trade_api_key"] = api_key


@trade.command(
    epilog="""Examples:

  aitbc trade create --source-chain ait-mainnet --dest-chain ait-side --sender 0x... --recipient 0x... --amount 100"""
)
@click.option("--source-chain", required=True, help="Source chain ID")
@click.option("--dest-chain", required=True, help="Destination chain ID")
@click.option("--sender", required=True, help="Sender address (source chain)")
@click.option("--recipient", required=True, help="Recipient address (dest chain)")
@click.option("--amount", required=True, type=int, help="Amount to trade")
@click.option("--offer-id", default=None, help="Associated offer ID")
@click.option("--price", default=0.0, type=float, help="Trade price")
@click.option("--quantity", default=0, type=int, help="Trade quantity")
@click.option("--format", type=click.Choice(["table", "json"]), default=None, help="Output format")
@click.pass_context
def create(ctx, source_chain, dest_chain, sender, recipient, amount, offer_id, price, quantity, format):
    """Create a new inter-chain trade between source and destination chains."""
    try:
        client = _get_client()
        params: dict[str, str | int | float | None] = {
            "source_chain": source_chain,
            "dest_chain": dest_chain,
            "sender": sender,
            "recipient": recipient,
            "amount": amount,
            "price": price,
            "quantity": quantity,
        }
        if offer_id:
            params["offer_id"] = offer_id
        result = client.post("/v1/trading/inter-chain/create", json=params)
        output(result, resolve_output_format(ctx, format))
    except NetworkError as e:
        abort(None, f"Network error: {e}")
    except _OPS_ERRORS as e:
        abort(None, f"Error creating trade: {e}")


@trade.command(
    epilog="""Examples:

  aitbc trade list

  aitbc trade list --status active --limit 50"""
)
@click.option("--status", default=None, help="Filter by status (pending, matched, completed, etc.)")
@click.option("--source-chain", default=None, help="Filter by source chain")
@click.option("--dest-chain", default=None, help="Filter by destination chain")
@click.option("--limit", default=100, type=int, help="Max results")
@click.option("--format", type=click.Choice(["table", "json"]), default=None, help="Output format")
@click.pass_context
def list(ctx, status, source_chain, dest_chain, limit, format):
    """List inter-chain trades with optional filters."""
    try:
        client = _get_client()
        params: dict[str, str | int] = {"limit": limit}
        if status:
            params["status"] = status
        if source_chain:
            params["source_chain"] = source_chain
        if dest_chain:
            params["dest_chain"] = dest_chain
        # List endpoints answer bare JSON arrays; get() narrows via
        # expect_object and raises TypeError on non-object bodies (#529).
        result = client.get_json("/v1/trading/inter-chain", params=params)
        output(result, resolve_output_format(ctx, format))
    except NetworkError as e:
        abort(None, f"Network error: {e}")
    except _OPS_ERRORS as e:
        abort(None, f"Error listing trades: {e}")


@trade.command(
    epilog="""Examples:

  aitbc trade chains

  aitbc trade chains --output json"""
)
@click.option("--format", type=click.Choice(["table", "json"]), default=None, help="Output format")
@click.pass_context
def chains(ctx, format):
    """List chains that participate in inter-chain trading."""
    try:
        client = _get_client()
        result = client.get_json("/v1/trading/chains")
        output(result, resolve_output_format(ctx, format))
    except NetworkError as e:
        abort(None, f"Network error: {e}")
    except _OPS_ERRORS as e:
        abort(None, f"Error listing chains: {e}")


@trade.command(
    epilog="""Examples:

  aitbc trade get --trade-id trade-123

  aitbc trade get --trade-id trade-123 --output json"""
)
@click.argument("trade_id")
@click.option("--format", type=click.Choice(["table", "json"]), default=None, help="Output format")
@click.pass_context
def get(ctx, trade_id, format):
    """Get details of a specific trade."""
    try:
        client = _get_client()
        result = client.get(f"/v1/trading/inter-chain/{trade_id}")
        output(result, resolve_output_format(ctx, format))
    except NetworkError as e:
        abort(None, f"Network error: {e}")
    except _OPS_ERRORS as e:
        abort(None, f"Error getting trade: {e}")


@trade.command(
    epilog="""Examples:

  aitbc trade status --trade-id trade-123

  aitbc trade status --trade-id trade-123 --output json"""
)
@click.option("--trade-id", required=True, help="Trade ID")
@click.option("--format", type=click.Choice(["table", "json"]), default=None, help="Output format")
@click.pass_context
def status(ctx, trade_id, format):
    """Get the status of a specific trade."""
    try:
        client = _get_client()
        result = client.get(f"/v1/trading/inter-chain/{trade_id}/status")
        output(result, resolve_output_format(ctx, format))
    except NetworkError as e:
        abort(None, f"Network error: {e}")
    except _OPS_ERRORS as e:
        abort(None, f"Error getting trade status: {e}")


@trade.command(
    epilog="""Examples:

  aitbc trade register-chain --chain-id ait-side --endpoint http://localhost:8202

  aitbc trade register-chain --chain-id ait-side --endpoint http://localhost:8202 --output json"""
)
@click.option("--chain-id", required=True, help="Chain ID to register")
@click.option("--endpoint", required=True, help="Blockchain node RPC URL for the chain")
@click.option("--format", type=click.Choice(["table", "json"]), default=None, help="Output format")
@click.pass_context
def register_chain(ctx, chain_id, endpoint, format):
    """Register a new chain for inter-chain trading."""
    try:
        client = _get_client()
        params: dict[str, str] = {"chain_id": chain_id, "endpoint": endpoint}
        result = client.post("/v1/trading/chains/register", json=params)
        output(result, resolve_output_format(ctx, format))
    except NetworkError as e:
        abort(None, f"Network error: {e}")
    except _OPS_ERRORS as e:
        abort(None, f"Error registering chain: {e}")


@trade.command(
    epilog="""Examples:

  aitbc trade health

  aitbc trade health --chain-id ait-mainnet"""
)
@click.option("--chain-id", required=True, help="Chain ID to check")
@click.option("--format", type=click.Choice(["table", "json"]), default=None, help="Output format")
@click.pass_context
def health(ctx, chain_id, format):
    """Check the health of inter-chain trading for a chain."""
    try:
        client = _get_client()
        result = client.get(f"/v1/trading/chains/{chain_id}/health")
        output(result, resolve_output_format(ctx, format))
    except NetworkError as e:
        abort(None, f"Network error: {e}")
    except _OPS_ERRORS as e:
        abort(None, f"Error checking chain health: {e}")


@trade.command(
    epilog="""Examples:

  aitbc trade history

  aitbc trade history --source-chain ait-mainnet --dest-chain ait-side"""
)
@click.option("--source-chain", default=None, help="Filter by source chain")
@click.option("--dest-chain", default=None, help="Filter by destination chain")
@click.option("--limit", default=50, type=int, help="Max results")
@click.option("--format", type=click.Choice(["table", "json"]), default=None, help="Output format")
@click.pass_context
def history(ctx, source_chain, dest_chain, limit, format):
    """Show the history of inter-chain trades between source and destination chains."""
    try:
        client = _get_client()
        params: dict[str, str | int] = {"limit": limit}
        if source_chain:
            params["source_chain"] = source_chain
        if dest_chain:
            params["dest_chain"] = dest_chain
        result = client.get_json("/v1/trading/inter-chain/history", params=params)
        output(result, resolve_output_format(ctx, format))
    except NetworkError as e:
        abort(None, f"Network error: {e}")
    except _OPS_ERRORS as e:
        abort(None, f"Error getting trade history: {e}")


@trade.command(
    epilog="""Examples:

  aitbc trade match --trade-id trade-123

  aitbc trade match --trade-id trade-123 --output json"""
)
@click.argument("trade_id")
@click.option("--format", type=click.Choice(["table", "json"]), default=None, help="Output format")
@click.pass_context
def match(ctx, trade_id, format):
    """Match a trade with a counterparty or settlement path."""
    try:
        client = _get_client()
        result = client.post(f"/v1/trading/inter-chain/{trade_id}/match")
        output(result, resolve_output_format(ctx, format))
    except NetworkError as e:
        abort(None, f"Network error: {e}")
    except _OPS_ERRORS as e:
        abort(None, f"Error matching trade: {e}")


@trade.command(
    epilog="""Examples:

  aitbc trade match-all

  aitbc trade match-all --output json"""
)
@click.option("--format", type=click.Choice(["table", "json"]), default=None, help="Output format")
@click.pass_context
def match_all(ctx, format):
    """Match all open inter-chain trades automatically."""
    try:
        client = _get_client()
        # The endpoint returns a bare JSON array of match results;
        # post() narrows via expect_object and raises TypeError (#4620).
        result = client.post_json("/v1/trading/inter-chain/match-all")
        # `list` is shadowed by this module's list command — use builtins.
        if isinstance(result, builtins.list) and not result and resolve_output_format(ctx, format) != "json":
            success("No pending trades matched.")
            return
        output(result, resolve_output_format(ctx, format))
    except NetworkError as e:
        abort(None, f"Network error: {e}")
    except _OPS_ERRORS as e:
        abort(None, f"Error matching trades: {e}")


# ============================================================================
# v0.8.1: Offer Sync Commands (B5)
# ============================================================================


@trade.command(
    epilog="""Examples:

  aitbc trade discover

  aitbc trade discover --source-chain ait-mainnet --dest-chain ait-side --service-type gpu"""
)
@click.option("--source-chain", default=None, help="Filter by source chain")
@click.option("--dest-chain", default=None, help="Filter by destination chain")
@click.option("--service-type", default=None, help="Filter by service type (e.g. gpu_market)")
@click.option("--min-price", default=None, type=float, help="Minimum price filter")
@click.option("--max-price", default=None, type=float, help="Maximum price filter")
@click.option("--region", default=None, help="Filter by region")
@click.option("--gpu-model", default=None, help="Filter by GPU model")
@click.option("--limit", default=100, type=int, help="Max results")
@click.option("--format", type=click.Choice(["table", "json"]), default=None, help="Output format")
@click.pass_context
def discover(ctx, source_chain, dest_chain, service_type, min_price, max_price, region, gpu_model, limit, format):
    """Discover trading offers across chains with optional filters."""
    try:
        client = _get_client()
        params: dict[str, str | int | float] = {"limit": limit}
        if source_chain:
            params["source_chain"] = source_chain
        if dest_chain:
            params["dest_chain"] = dest_chain
        if service_type:
            params["service_type"] = service_type
        if min_price is not None:
            params["min_price"] = min_price
        if max_price is not None:
            params["max_price"] = max_price
        if region:
            params["region"] = region
        if gpu_model:
            params["gpu_model"] = gpu_model
        result = client.post("/v1/trading/offers/discover", json=params)
        output(result, resolve_output_format(ctx, format))
    except NetworkError as e:
        abort(None, f"Network error: {e}")
    except _OPS_ERRORS as e:
        abort(None, f"Error discovering offers: {e}")


@trade.command(
    epilog="""Examples:

  aitbc trade sync

  aitbc trade sync --chain-id ait-mainnet --service-type gpu"""
)
@click.option("--chain-id", default=None, help="Sync specific chain (default: all chains)")
@click.option("--service-type", default=None, help="Sync specific service type")
@click.option("--force", is_flag=True, default=False, help="Force sync even if offers are fresh")
@click.option("--format", type=click.Choice(["table", "json"]), default=None, help="Output format")
@click.pass_context
def sync(ctx, chain_id, service_type, force, format):
    """Sync trading data for a chain and service type."""
    try:
        client = _get_client()
        params: dict[str, str | bool] = {"force": force}
        if chain_id:
            params["chain_id"] = chain_id
        if service_type:
            params["service_type"] = service_type
        result = client.post("/v1/trading/offers/sync", json=params)
        output(result, resolve_output_format(ctx, format))
    except NetworkError as e:
        abort(None, f"Network error: {e}")
    except _OPS_ERRORS as e:
        abort(None, f"Error syncing offers: {e}")


@trade.command(
    name="sync-status",
    epilog="""Examples:

  aitbc trade sync-status

  aitbc trade sync-status --output json""",
)
@click.option("--format", type=click.Choice(["table", "json"]), default=None, help="Output format")
@click.pass_context
def sync_status(ctx, format):
    """Get the inter-chain trading sync status."""
    try:
        client = _get_client()
        result = client.get_json("/v1/trading/offers/sync-status")
        output(result, resolve_output_format(ctx, format))
    except NetworkError as e:
        abort(None, f"Network error: {e}")
    except _OPS_ERRORS as e:
        abort(None, f"Error getting sync status: {e}")


# ============================================================================
# v0.8.2: Offer Subscription Commands (B6)
# ============================================================================


@trade.command(
    epilog="""Examples:

  aitbc trade watch

  aitbc trade watch --chain-id ait-mainnet --service-type gpu"""
)
@click.option("--chain-id", default=None, help="Filter by chain ID")
@click.option("--service-type", default=None, help="Filter by service type")
@click.option("--min-price", default=None, type=float, help="Minimum price filter")
@click.option("--max-price", default=None, type=float, help="Maximum price filter")
@click.option("--region", default=None, help="Filter by region")
@click.option("--gpu-model", default=None, help="Filter by GPU model")
@click.option("--max-events", default=None, type=int, help="Stop after this many events (default: run until interrupted)")
@click.option("--timeout", default=None, type=float, help="Stop after this many seconds (default: run until interrupted)")
@click.option("--format", type=click.Choice(["table", "json"]), default=None, help="Output format")
@click.pass_context
def watch(ctx, chain_id, service_type, min_price, max_price, region, gpu_model, max_events, timeout, format):
    """Watch for new trading offers matching filters."""
    import asyncio
    import json as _json

    from aitbc.trading.subscription_client import OfferSubscriptionClient
    from aitbc.trading.subscription_types import OfferSubscription

    rpc_url = _get_client().base_url

    async def _watch() -> None:
        sub = OfferSubscription(
            chain_id=chain_id,
            service_type=service_type,
            min_price=min_price,
            max_price=max_price,
            region=region,
            gpu_model=gpu_model,
        )
        target_chain = chain_id or "ait-hub"
        key = _trading_api_key()
        client = OfferSubscriptionClient(
            rpc_url=rpc_url,
            node_id=f"cli-watch-{target_chain}",
            api_key=key,
        )
        seen = 0
        try:
            async for event in client.subscribe(target_chain, sub):
                click.echo(_json.dumps(event.to_dict(), indent=2))
                seen += 1
                if max_events is not None and seen >= max_events:
                    break
        except KeyboardInterrupt:
            logger.debug("Offer watch interrupted by user", exc_info=True)
            pass
        finally:
            await client.close()

    try:
        # wait_for bounds the whole stream — including the idle case where no
        # event ever arrives — where a per-event deadline check could not fire.
        asyncio.run(asyncio.wait_for(_watch(), timeout=timeout) if timeout else _watch())
    except asyncio.TimeoutError:
        click.echo(f"Watch timed out after {timeout}s")
    except KeyboardInterrupt:
        click.echo("Stopped watching")
    except _OPS_ERRORS as e:
        abort(None, f"Error watching offers: {e}")


@trade.command(
    name="subscription-status",
    epilog="""Examples:

  aitbc trade subscription-status

  aitbc trade subscription-status --output json""",
)
@click.option("--format", type=click.Choice(["table", "json"]), default=None, help="Output format")
@click.pass_context
def subscription_status(ctx, format):
    """Show the subscription status for trading updates."""
    try:
        client = _get_client()
        result = client.get_json("/v1/trading/offers/subscription-status")
        output(result, resolve_output_format(ctx, format))
    except NetworkError as e:
        abort(None, f"Network error: {e}")
    except _OPS_ERRORS as e:
        abort(None, f"Error getting subscription status: {e}")


@trade.command(
    epilog="""Examples:

  aitbc trade search --query gpu

  aitbc trade search --query gpu --chain-id ait-mainnet"""
)
@click.option("--query", default="", help="Search query text")
@click.option("--chain-id", default=None, help="Filter by chain ID")
@click.option("--service-type", default=None, help="Filter by service type")
@click.option("--min-price", default=None, type=float, help="Minimum price filter")
@click.option("--max-price", default=None, type=float, help="Maximum price filter")
@click.option("--limit", default=100, type=int, help="Max results")
@click.option("--format", type=click.Choice(["table", "json"]), default=None, help="Output format")
@click.pass_context
def search(ctx, query, chain_id, service_type, min_price, max_price, limit, format):
    """Search trading offers with a query."""
    try:
        client = _get_client()
        params: dict[str, str | int | float] = {"q": query, "limit": limit}
        if chain_id:
            params["chain_id"] = chain_id
        if service_type:
            params["service_type"] = service_type
        if min_price is not None:
            params["min_price"] = min_price
        if max_price is not None:
            params["max_price"] = max_price
        result = client.get_json("/v1/trading/offers/search", params=params)
        output(result, resolve_output_format(ctx, format))
    except NetworkError as e:
        abort(None, f"Network error: {e}")
    except _OPS_ERRORS as e:
        abort(None, f"Error searching offers: {e}")


# ============================================================================
# v0.9.0 §B9: Settlement Commands
# ============================================================================


def _run_settlement_coro(coro):
    """Run an async settlement coroutine in a sync CLI context."""
    import asyncio

    try:
        loop = asyncio.get_event_loop()
        if loop.is_running():  # pragma: no cover — nested loop (not expected in CLI)
            import concurrent.futures

            with concurrent.futures.ThreadPoolExecutor() as pool:
                return pool.submit(lambda: asyncio.run(coro)).result()
    except RuntimeError:
        logger.debug("No running event loop; falling through to asyncio.run", exc_info=True)
        pass  # no running loop — fall through to asyncio.run
    return asyncio.run(coro)


@trade.command(
    name="lock-escrow",
    epilog="""Examples:

  aitbc trade lock-escrow --trade-id trade-123""",
)
@click.option("--trade-id", required=True, help="Trade ID to lock escrow for")
@click.option("--node-url", default="http://localhost:8202", help="Blockchain node RPC URL")
@click.option("--api-key", default=None, help="Blockchain RPC API key (default: config / $BLOCKCHAIN_RPC_API_KEY)")
@click.option("--timeout", type=int, default=None, help="Escrow timeout in seconds")
@click.option("--format", type=click.Choice(["table", "json"]), default=None, help="Output format")
@click.pass_context
def lock_escrow_cmd(ctx, trade_id, node_url, api_key, timeout, format):
    """Lock escrow for a trade — RETIRED (#2385).

    Inter-chain HTLC settlement cannot seal at block version 9; the node
    answers 410 Gone. Kept for interface compatibility — use
    ``trade settlement-status`` for the read-only view.
    """
    try:
        from aitbc.settlement.client import SettlementClient
        from aitbc.settlement.types import SettlementConfig

        config = SettlementConfig(settlement_rpc_url=node_url)
        rpc_key = _resolve_rpc_api_key(api_key)

        async def _run():
            async with SettlementClient(config, api_key=rpc_key) as client:
                # Look up the trade via the trading service to get chain/sender/recipient/amount
                http_client = _get_client()
                trade = http_client.get(f"/v1/trading/inter-chain/{trade_id}")
                if not isinstance(trade, dict):
                    raise ValueError(f"Trade {trade_id} not found")
                return await client.create_escrow(
                    trade_id=trade_id,
                    source_chain=trade.get("source_chain", ""),
                    dest_chain=trade.get("dest_chain", ""),
                    sender=trade.get("sender", ""),
                    recipient=trade.get("recipient", ""),
                    amount=trade.get("amount", 0),
                    timeout_seconds=timeout,
                )

        result = _run_settlement_coro(_run())
        output(result, resolve_output_format(ctx, format))
    except NetworkError as e:
        abort(None, f"Network error: {e}")
    except _OPS_ERRORS as e:
        retired = retired_surface_message(e)
        if retired is not None:
            abort(None, f"Settlement is retired: {retired}")
        abort(None, f"Error locking escrow: {e}")


@trade.command(
    name="settle",
    epilog="""Examples:

  aitbc trade settle --trade-id trade-123 --secret '...'

  aitbc trade settle --trade-id trade-123 --secret '...' --node-url http://localhost:8202""",
)
@click.option("--trade-id", required=True, help="Trade ID to settle")
@click.option("--secret", required=True, help="HTLC secret to reveal")
@click.option("--node-url", default="http://localhost:8202", help="Blockchain node RPC URL")
@click.option("--api-key", default=None, help="Blockchain RPC API key (default: config / $BLOCKCHAIN_RPC_API_KEY)")
@click.option("--format", type=click.Choice(["table", "json"]), default=None, help="Output format")
@click.pass_context
def settle_cmd(ctx, trade_id, secret, node_url, api_key, format):
    """Settle a trade with a secret — RETIRED (#2385).

    Inter-chain HTLC settlement cannot seal at block version 9; the node
    answers 410 Gone. ``--secret`` stays in the interface but the call can
    never succeed.
    """
    try:
        from aitbc.settlement.client import SettlementClient
        from aitbc.settlement.types import SettlementConfig

        config = SettlementConfig(settlement_rpc_url=node_url)
        rpc_key = _resolve_rpc_api_key(api_key)

        async def _run():
            # Look up the trade's escrow_id via the trading service
            http_client = _get_client()
            trade = http_client.get(f"/v1/trading/inter-chain/{trade_id}")
            if not isinstance(trade, dict):
                raise ValueError(f"Trade {trade_id} not found")
            escrow_id = trade.get("escrow_id")
            if not escrow_id:
                # #4743: settle is retired — never point the user at the
                # retired lock-escrow command; surface the retirement.
                abort(None, f"Settlement is retired: {RETIRED_SURFACE_MESSAGE}")
                return None
            async with SettlementClient(config, api_key=rpc_key) as client:
                return await client.settle(escrow_id, secret)

        result = _run_settlement_coro(_run())
        if result is not None:
            output(result, resolve_output_format(ctx, format))
    except NetworkError as e:
        abort(None, f"Network error: {e}")
    except CLIError:
        raise
    except _OPS_ERRORS as e:
        retired = retired_surface_message(e)
        if retired is not None:
            abort(None, f"Settlement is retired: {retired}")
        abort(None, f"Error settling trade: {e}")


@trade.command(
    name="settlement-status",
    epilog="""Examples:

  aitbc trade settlement-status --trade-id trade-123

  aitbc trade settlement-status --trade-id trade-123 --node-url http://localhost:8202""",
)
@click.option("--trade-id", required=True, help="Trade ID to check")
@click.option("--node-url", default="http://localhost:8202", help="Blockchain node RPC URL")
@click.option("--api-key", default=None, help="Blockchain RPC API key (default: config / $BLOCKCHAIN_RPC_API_KEY)")
@click.option("--format", type=click.Choice(["table", "json"]), default=None, help="Output format")
@click.pass_context
def settlement_status_cmd(ctx, trade_id, node_url, api_key, format):
    """Get the settlement status of a trade."""
    try:
        from aitbc.settlement.client import SettlementClient
        from aitbc.settlement.types import SettlementConfig

        config = SettlementConfig(settlement_rpc_url=node_url)
        rpc_key = _resolve_rpc_api_key(api_key)

        async def _run():
            # Look up the trade's escrow_id via the trading service
            http_client = _get_client()
            trade = http_client.get(f"/v1/trading/inter-chain/{trade_id}")
            if not isinstance(trade, dict):
                raise ValueError(f"Trade {trade_id} not found")
            escrow_id = trade.get("escrow_id")
            if not escrow_id:
                return {
                    "trade_id": trade_id,
                    "settlement_phase": trade.get("settlement_phase", "none"),
                    "escrow_id": None,
                    "escrow_status": "none",
                }
            async with SettlementClient(config, api_key=rpc_key) as client:
                status = await client.get_escrow_status(escrow_id)
            return {
                "trade_id": trade_id,
                "settlement_phase": trade.get("settlement_phase", "none"),
                "escrow_id": escrow_id,
                "escrow_status": status,
            }

        result = _run_settlement_coro(_run())
        if result is not None:
            output(result, resolve_output_format(ctx, format))
    except NetworkError as e:
        abort(None, f"Network error: {e}")
    except _OPS_ERRORS as e:
        abort(None, f"Error getting settlement status: {e}")


@trade.command(
    name="refund",
    epilog="""Examples:

  aitbc trade refund --trade-id trade-123""",
)
@click.option("--trade-id", required=True, help="Trade ID to refund")
@click.option("--node-url", default="http://localhost:8202", help="Blockchain node RPC URL")
@click.option("--api-key", default=None, help="Blockchain RPC API key (default: config / $BLOCKCHAIN_RPC_API_KEY)")
@click.option("--format", type=click.Choice(["table", "json"]), default=None, help="Output format")
@click.pass_context
def refund_cmd(ctx, trade_id, node_url, api_key, format):
    """Refund a trade — RETIRED (#2385).

    Inter-chain HTLC settlement cannot seal at block version 9; the node
    answers 410 Gone. Escrows that can never settle are driven to a
    terminal failed state by the node monitor.
    """
    try:
        from aitbc.settlement.client import SettlementClient
        from aitbc.settlement.types import SettlementConfig

        config = SettlementConfig(settlement_rpc_url=node_url)
        rpc_key = _resolve_rpc_api_key(api_key)

        async def _run():
            # Look up the trade's escrow_id via the trading service
            http_client = _get_client()
            trade = http_client.get(f"/v1/trading/inter-chain/{trade_id}")
            if not isinstance(trade, dict):
                raise ValueError(f"Trade {trade_id} not found")
            escrow_id = trade.get("escrow_id")
            if not escrow_id:
                # #4743: refund is retired — surface the retirement instead
                # of telling the user to run the retired lock-escrow command.
                abort(None, f"Settlement is retired: {RETIRED_SURFACE_MESSAGE}")
                return None
            async with SettlementClient(config, api_key=rpc_key) as client:
                return await client.refund(escrow_id)

        result = _run_settlement_coro(_run())
        if result is not None:
            output(result, resolve_output_format(ctx, format))
    except NetworkError as e:
        abort(None, f"Network error: {e}")
    except CLIError:
        raise
    except _OPS_ERRORS as e:
        retired = retired_surface_message(e)
        if retired is not None:
            abort(None, f"Settlement is retired: {retired}")
        abort(None, f"Error refunding trade: {e}")


__all__ = ["trade"]
