"""Blockchain Explorer commands for AITBC CLI"""

import json
from typing import Any

import click
import httpx

from aitbc.exceptions import AITBCError
from ..config import get_config
from ..utils import success
from ..utils.error_handling import CLIError, abort
from ..utils.http_client import (
    AITBCHTTPClient,
    NetworkError,
    get_logger,
    http_error_detail,
    server_answered_status,
)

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

logger = get_logger(__name__)


@click.group(
    epilog="""Examples:

  aitbc explorer chain-head

  aitbc explorer block --height 100"""
)
def explorer():
    """Explore the blockchain: blocks, transactions, addresses, providers, stats, and supported chains."""
    pass


def get_explorer_client() -> AITBCHTTPClient:
    """Get Explorer API client"""
    config = get_config()
    return AITBCHTTPClient(base_url=config.explorer_api_url, timeout=30)


def _explorer_failure(e: NetworkError, not_found_msg: str | None = None) -> str:
    """An HTTP answer means the explorer responded — a refusal, not an
    outage; only transport failures are 'unavailable' (#4694)."""
    status = server_answered_status(e)
    if status == 404:
        return not_found_msg or "Not found"
    if status is not None:
        return f"Explorer API refused the request (HTTP {status}): {http_error_detail(e) or e}"
    return f"Explorer API unavailable: {e}"


@explorer.command(
    epilog="""Examples:

  aitbc explorer chain-head

  aitbc explorer chain-head --chain-id ait-mainnet"""
)
@click.option("--chain-id", help="Chain ID to query")
def chain_head(chain_id: str | None):
    """Get the current chain head and its latest block height."""
    try:
        client = get_explorer_client()
        params = {"chain_id": chain_id} if chain_id else {}
        result = client.get("/api/chain/head", params=params)

        if result:
            success("Chain Head")
            click.echo(json.dumps(result, indent=2))
        else:
            abort(None, "No chain head data available")
    except NetworkError as e:
        abort(None, _explorer_failure(e), from_exception=e)
    except _OPS_ERRORS as e:
        abort(None, f"Error getting chain head: {e}", from_exception=e)


@explorer.command(
    epilog="""Examples:

  aitbc explorer latest-blocks

  aitbc explorer latest-blocks --limit 20 --offset 0"""
)
@click.option("--limit", default=10, help="Number of blocks to return")
@click.option("--offset", default=0, help="Offset for pagination")
@click.option("--chain-id", help="Chain ID to query")
def latest_blocks(limit: int, offset: int, chain_id: str | None):
    """List the latest blocks with optional limit, offset, and chain filters."""
    try:
        client = get_explorer_client()
        params: dict[str, str | int | None] = {"limit": limit, "offset": offset}
        if chain_id:
            params["chain_id"] = chain_id

        result = client.get("/api/blocks/latest", params=params)
        blocks = result.get("blocks", [])

        success(f"Latest {len(blocks)} blocks")
        click.echo(json.dumps(blocks, indent=2))
    except NetworkError as e:
        abort(None, _explorer_failure(e), from_exception=e)
    except _OPS_ERRORS as e:
        abort(None, f"Error getting latest blocks: {e}", from_exception=e)


@explorer.command(
    epilog="""Examples:

  aitbc explorer non-empty-blocks

  aitbc explorer non-empty-blocks --limit 20 --chain-id ait-mainnet"""
)
@click.option("--limit", default=10, help="Number of blocks to return")
@click.option("--offset", default=0, help="Offset for pagination")
@click.option("--chain-id", help="Chain ID to query")
def non_empty_blocks(limit: int, offset: int, chain_id: str | None):
    """List non-empty blocks with optional limit, offset, and chain filters."""
    try:
        client = get_explorer_client()
        params: dict[str, str | int | None] = {"limit": limit, "offset": offset}
        if chain_id:
            params["chain_id"] = chain_id

        result = client.get("/api/blocks/non-empty", params=params)
        blocks = result.get("blocks", [])

        success(f"Non-empty blocks: {len(blocks)}")
        click.echo(json.dumps(blocks, indent=2))
    except NetworkError as e:
        abort(None, _explorer_failure(e), from_exception=e)
    except _OPS_ERRORS as e:
        abort(None, f"Error getting non-empty blocks: {e}", from_exception=e)


@explorer.command(
    epilog="""Examples:

  aitbc explorer block --height 100

  aitbc explorer block --height 100 --chain-id ait-mainnet"""
)
@click.option("--height", "height", required=True, type=int, help="The Height.")
@click.option("--chain-id", help="Chain ID to query")
def block(height: int, chain_id: str | None):
    """Get a block by its height on the specified chain."""
    try:
        client = get_explorer_client()
        params = {"chain_id": chain_id} if chain_id else {}
        result = client.get(f"/api/blocks/{height}", params=params)

        if result:
            success(f"Block at height {height}")
            click.echo(json.dumps(result, indent=2))
        else:
            abort(None, f"Block at height {height} not found")
    except NetworkError as e:
        abort(None, _explorer_failure(e, f"Block at height {height} not found"))
    except _OPS_ERRORS as e:
        abort(None, f"Error getting block: {e}", from_exception=e)


@explorer.command(
    epilog="""Examples:

  aitbc explorer block-by-hash --block-hash 0x...

  aitbc explorer block-by-hash --block-hash 0x... --chain-id ait-mainnet"""
)
@click.option("--block-hash", "block_hash", required=True, help="The Block hash.")
@click.option("--chain-id", help="Chain ID to query")
def block_by_hash(block_hash: str, chain_id: str | None):
    """Get a block by its hash on the specified chain."""
    try:
        client = get_explorer_client()
        params = {"chain_id": chain_id} if chain_id else {}
        result = client.get(f"/api/blocks/by-hash/{block_hash}", params=params)

        if result:
            success(f"Block with hash {block_hash}")
            click.echo(json.dumps(result, indent=2))
        else:
            abort(None, f"Block with hash {block_hash} not found")
    except NetworkError as e:
        abort(None, _explorer_failure(e, f"Block with hash {block_hash} not found"))
    except _OPS_ERRORS as e:
        abort(None, f"Error getting block by hash: {e}", from_exception=e)


@explorer.command(
    epilog="""Examples:

  aitbc explorer transaction --tx-hash 0x...

  aitbc explorer transaction --tx-hash 0x... --chain-id ait-mainnet"""
)
@click.option("--tx-hash", "tx_hash", required=True, help="The Tx hash.")
@click.option("--chain-id", help="Chain ID to query")
def transaction(tx_hash: str, chain_id: str | None):
    """Get a transaction summary by its hash."""
    try:
        client = get_explorer_client()
        params = {"chain_id": chain_id} if chain_id else {}
        result = client.get(f"/api/transactions/by-hash/{tx_hash}", params=params)

        if result:
            success(f"Transaction {tx_hash}")
            click.echo(json.dumps(result, indent=2))
        else:
            abort(None, f"Transaction {tx_hash} not found")
    except NetworkError as e:
        abort(None, _explorer_failure(e, f"Transaction {tx_hash} not found"))
    except _OPS_ERRORS as e:
        abort(None, f"Error getting transaction: {e}", from_exception=e)


@explorer.command(
    epilog="""Examples:

  aitbc explorer transaction-by-hash --tx-hash 0x...

  aitbc explorer transaction-by-hash --tx-hash 0x... --chain-id ait-mainnet"""
)
@click.option("--tx-hash", "tx_hash", required=True, help="The Tx hash.")
@click.option("--chain-id", help="Chain ID to query")
def transaction_by_hash(tx_hash: str, chain_id: str | None):
    """Get full transaction details by its hash."""
    try:
        client = get_explorer_client()
        params = {"chain_id": chain_id} if chain_id else {}
        result = client.get(f"/api/transactions/by-hash/{tx_hash}", params=params)

        if result:
            success(f"Transaction details for {tx_hash}")
            click.echo(json.dumps(result, indent=2))
        else:
            abort(None, f"Transaction {tx_hash} not found")
    except NetworkError as e:
        abort(None, _explorer_failure(e, f"Transaction {tx_hash} not found"))
    except _OPS_ERRORS as e:
        abort(None, f"Error getting transaction details: {e}", from_exception=e)


@explorer.command(
    epilog="""Examples:

  aitbc explorer search-transactions --address 0x...

  aitbc explorer search-transactions --address 0x... --limit 50"""
)
@click.option("--address", "address", required=True, help="Blockchain address to fund.")
@click.option("--limit", default=100, help="Number of transactions to return")
@click.option("--chain-id", help="Chain ID to query")
def search_transactions(address: str, limit: int, chain_id: str | None):
    """Search transactions for an address with a result limit."""
    try:
        client = get_explorer_client()
        params = {"address": address, "limit": limit}
        if chain_id:
            params["chain_id"] = chain_id

        result = client.get("/api/transactions/search", params=params)
        transactions = result.get("transactions", [])

        success(f"Found {len(transactions)} transactions for {address}")
        click.echo(json.dumps(transactions, indent=2))
    except NetworkError as e:
        abort(None, _explorer_failure(e), from_exception=e)
    except _OPS_ERRORS as e:
        abort(None, f"Error searching transactions: {e}", from_exception=e)


@explorer.command(
    epilog="""Examples:

  aitbc explorer blocks-by-address --address 0x...

  aitbc explorer blocks-by-address --address 0x... --limit 20"""
)
@click.option("--address", "address", required=True, help="Blockchain address to fund.")
@click.option("--limit", default=50, help="Number of blocks to return")
@click.option("--chain-id", help="Chain ID to query")
def blocks_by_address(address: str, limit: int, chain_id: str | None):
    """Get blocks containing transactions for a given address."""
    try:
        client = get_explorer_client()
        params = {"address": address, "limit": limit}
        if chain_id:
            params["chain_id"] = chain_id

        result = client.get(f"/api/blocks/by-address/{address}", params=params)
        blocks = result.get("blocks", [])

        success(f"Found {len(blocks)} blocks for {address}")
        click.echo(json.dumps(blocks, indent=2))
    except NetworkError as e:
        abort(None, _explorer_failure(e), from_exception=e)
    except _OPS_ERRORS as e:
        abort(None, f"Error getting blocks by address: {e}", from_exception=e)


# The activity endpoint buckets by day; sub-day periods resolve to one day
# of daily buckets (#2409 — previously `period` was sent verbatim, ignored
# by the API's `days` param, and the CLI printed the requested period as if
# it were honoured, e.g. "24h" over a month of data).
_PERIOD_TO_DAYS = {"1h": 1, "24h": 1, "7d": 7, "30d": 30}


@explorer.command(
    epilog="""Examples:

  aitbc explorer activity-timeline

  aitbc explorer activity-timeline --period 7d --chain-id ait-mainnet"""
)
@click.option(
    "--period",
    default="30d",
    type=click.Choice(sorted(_PERIOD_TO_DAYS)),
    help="Time period (1h, 24h, 7d, 30d); daily granularity — sub-day periods return the last day",
)
@click.option("--chain-id", help="Chain ID to query")
def activity_timeline(period: str, chain_id: str | None):
    """Get the daily transaction activity timeline for a period."""
    days = _PERIOD_TO_DAYS[period]
    try:
        client = get_explorer_client()
        params: dict[str, Any] = {"days": days}
        if chain_id:
            params["chain_id"] = chain_id

        result = client.get("/api/analytics/activity", params=params)

        if result:
            success(f"Activity timeline for the last {days} day{'s' if days != 1 else ''}")
            click.echo(json.dumps(result, indent=2))
        else:
            abort(None, "No activity data available")
    except NetworkError as e:
        abort(None, _explorer_failure(e), from_exception=e)
    except _OPS_ERRORS as e:
        abort(None, f"Error getting activity timeline: {e}", from_exception=e)


@explorer.command(
    epilog="""Examples:

  aitbc explorer network-stats

  aitbc explorer network-stats --chain-id ait-mainnet"""
)
@click.option("--chain-id", help="Chain ID to query")
def network_stats(chain_id: str | None):
    """Get network-wide statistics for a chain."""
    try:
        client = get_explorer_client()
        params = {"chain_id": chain_id} if chain_id else {}
        result = client.get("/api/analytics/network-stats", params=params)

        if result:
            success("Network Statistics")
            click.echo(json.dumps(result, indent=2))
        else:
            abort(None, "No network stats available")
    except NetworkError as e:
        abort(None, _explorer_failure(e), from_exception=e)
    except _OPS_ERRORS as e:
        abort(None, f"Error getting network stats: {e}", from_exception=e)


@explorer.command(
    epilog="""Examples:

  aitbc explorer provider-reputation --provider-id provider-1

  aitbc explorer provider-reputation --provider-id provider-1 --chain-id ait-mainnet"""
)
@click.option("--provider-id", "provider_id", required=True, help="The Provider id.")
@click.option("--chain-id", help="Chain ID to query")
def provider_reputation(provider_id: str, chain_id: str | None):
    """Get reputation information for a provider by ID."""
    try:
        client = get_explorer_client()
        params = {"chain_id": chain_id} if chain_id else {}
        result = client.get(f"/api/analytics/provider-reputation/{provider_id}", params=params)

        if result:
            success(f"Reputation for provider {provider_id}")
            click.echo(json.dumps(result, indent=2))
        else:
            abort(None, f"No reputation data for provider {provider_id}")
    except NetworkError as e:
        abort(None, _explorer_failure(e), from_exception=e)
    except _OPS_ERRORS as e:
        abort(None, f"Error getting provider reputation: {e}", from_exception=e)


@explorer.command(
    epilog="""Examples:

  aitbc explorer top-addresses

  aitbc explorer top-addresses --limit 50 --chain-id ait-mainnet"""
)
@click.option("--limit", default=20, help="Number of addresses to return")
@click.option("--chain-id", help="Chain ID to query")
def top_addresses(limit: int, chain_id: str | None):
    """List the top addresses by balance on a chain."""
    try:
        client = get_explorer_client()
        params: dict[str, str | int] = {"limit": limit}
        if chain_id:
            params["chain_id"] = chain_id

        result = client.get("/api/analytics/top-addresses", params=params)
        addresses = result.get("addresses", [])

        success(f"Top {len(addresses)} addresses")
        click.echo(json.dumps(addresses, indent=2))
    except NetworkError as e:
        abort(None, _explorer_failure(e), from_exception=e)
    except _OPS_ERRORS as e:
        abort(None, f"Error getting top addresses: {e}", from_exception=e)


@explorer.command(
    epilog="""Examples:

  aitbc explorer chains

  aitbc explorer chains --output json"""
)
def chains():
    """List all supported chains and their basic configuration."""
    try:
        client = get_explorer_client()
        result = client.get("/api/chains")

        if result:
            success("Supported Chains")
            click.echo(json.dumps(result, indent=2))
        else:
            abort(None, "No chains data available")
    except NetworkError as e:
        abort(None, _explorer_failure(e), from_exception=e)
    except _OPS_ERRORS as e:
        abort(None, f"Error getting chains: {e}", from_exception=e)
