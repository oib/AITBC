"""
Node management commands for AITBC
"""

import click

from .bridge import (
    approve_bridge_command,
    list_bridges_command,
    reject_bridge_command,
    request_bridge_command,
)
from .chain import list_chains_command, start_chain_command, stop_chain_command
from .hub import list_hubs_command, register_hub_command, unregister_hub_command
from .island import (
    create_island_command,
    health_command,
    island_info_command,
    join_island_command,
    leave_island_command,
    list_islands_command,
)
from .main import node
from .mempool import dead_letter_command, requeue_command, seed_command
from .monitor import monitor_command, test_command


# Attach main commands
@node.command(
    epilog="""Examples:

  aitbc node monitor --node-id node-1

  aitbc node monitor --node-id node-1 --realtime"""
)
@click.option("--node-id", "node_id", required=True, help="The Node id.")
@click.option("--realtime", is_flag=True, help="Real-time monitoring")
@click.option("--interval", default=5, type=click.IntRange(min=1), help="Update interval in seconds")
@click.pass_context
def monitor(ctx, node_id, realtime, interval):
    """Monitor activity for a specific node."""
    monitor_command(ctx, node_id, realtime, interval)


@node.command(
    epilog="""Examples:

  aitbc node test --node-id node-1"""
)
@click.option("--node-id", "node_id", required=True, help="The Node id.")
@click.pass_context
def test(ctx, node_id):
    """Test connectivity to a specific node."""
    test_command(ctx, node_id)


# Island group
@node.group(
    epilog="""Examples:

  aitbc node island create --island-name hub-island

  aitbc node island list"""
)
def island():
    """Manage islands in the federated mesh."""
    pass


@island.command(
    epilog="""Examples:

  aitbc node island create --island-name hub-island

  aitbc node island create --island-id uuid --island-name hub --chain-id ait-mainnet"""
)
@click.option("--island-id", help="Island ID (UUID), generates new if not provided")
@click.option("--island-name", default="default", help="Human-readable island name")
@click.option("--chain-id", help="Chain ID for this island")
@click.option("--node-url", default="http://127.0.0.1:8202", help="Local node RPC URL the island is registered on")
@click.pass_context
def create(ctx, island_id, island_name, chain_id, node_url):
    """Create a new island on the local node (registered as its hub)."""
    create_island_command(ctx, island_id, island_name, chain_id, node_url=node_url)


@island.command(
    epilog="""Examples:

  aitbc node island join --island-id uuid --island-name hub --chain-id ait-mainnet

  aitbc node island join --island-id uuid --island-name hub --chain-id ait-mainnet --hub hub.example.net"""
)
@click.option("--island-id", "island_id", required=True, help="The Island id.")
@click.option("--island-name", "island_name", required=True, help="The Island name.")
@click.option("--chain-id", "chain_id", required=True, help="The Chain id.")
@click.option("--hub", default="hub.aitbc.invalid", help="Hub domain name to connect to")
@click.option("--is-hub", is_flag=True, help="Register this node as a hub for the island")
@click.option("--rpc-url", default=None, help="RPC base URL for the join request (defaults to config.blockchain_rpc_url)")
@click.pass_context
def join(ctx, island_id, island_name, chain_id, hub, is_hub, rpc_url):
    """Join an existing island by ID, name, and chain."""
    join_island_command(ctx, island_id, island_name, chain_id, hub, is_hub, rpc_url=rpc_url)


@island.command(
    epilog="""Examples:

  aitbc node island leave --island-id uuid"""
)
@click.option("--island-id", "island_id", required=True, help="The Island id.")
@click.pass_context
def leave(ctx, island_id):
    """Leave an island by its ID."""
    leave_island_command(ctx, island_id)


@island.command(
    name="list-islands",
    epilog="""Examples:

  aitbc node island list-islands

  aitbc node island list-islands --node-url http://127.0.0.1:8202""",
)
@click.option("--node-url", default="http://127.0.0.1:8202", help="Local node RPC URL")
@click.pass_context
def list_islands(ctx, node_url):
    """List all known islands from the node's island manager."""
    list_islands_command(ctx, node_url=node_url)


@island.command(
    name="list",
    epilog="""Examples:

  aitbc node island list

  aitbc node island list --node-url http://127.0.0.1:8202""",
)
@click.option("--node-url", default="http://127.0.0.1:8202", help="Local node RPC URL")
@click.pass_context
def list_islands_alias(ctx, node_url):
    """List all known islands (alias for list-islands)."""
    list_islands_command(ctx, node_url=node_url)


@island.command(
    epilog="""Examples:

  aitbc node island info --island-id uuid

  aitbc node island info --island-id uuid --node-url http://127.0.0.1:8202"""
)
@click.option("--island-id", "island_id", required=True, help="The Island id.")
@click.option("--node-url", default="http://127.0.0.1:8202", help="Local node RPC URL")
@click.pass_context
def island_info(ctx, island_id, node_url):
    """Get detailed information for an island."""
    island_info_command(ctx, island_id, node_url=node_url)


@island.command(
    epilog="""Examples:

  aitbc node island health

  aitbc node island health --all"""
)
@click.option("--node-url", default="http://127.0.0.1:8202", help="Local node RPC URL")
@click.option("--all", "show_all", is_flag=True, help="Show all islands including default")
@click.pass_context
def health(ctx, node_url, show_all):
    """Show health status of connected islands."""
    health_command(ctx, node_url=node_url, show_all=show_all)


# Hub group
@node.group(
    epilog="""Examples:

  aitbc node hub list-hubs

  aitbc node hub register --public-address 1.2.3.4"""
)
def hub():
    """Register, unregister, and list hub nodes in the federated mesh."""
    pass


@hub.command(
    epilog="""Examples:

  aitbc node hub register --public-address 1.2.3.4 --public-port 8202

  aitbc node hub register --public-address 1.2.3.4 --redis-url redis://localhost:6379"""
)
@click.option("--public-address", help="Public IP address")
@click.option("--public-port", type=int, help="Public port")
@click.option(
    "--redis-url",
    default=None,
    help="Redis URL for persistence (default: redis_url config / REDIS_URL env, else redis://localhost:6379)",
)
@click.option("--redis-password", default=None, help="Redis password (or REDIS_PASSWORD env) if the URL has none")
@click.option("--hub-discovery-url", default="hub.aitbc.invalid", help="DNS hub discovery URL")
@click.option("--island-id", "island_id", default=None, help="Island ID (default: ISLAND_ID env)")
@click.option("--island-name", "island_name", default=None, help="Island name (default: ISLAND_NAME env, else 'default')")
@click.pass_context
def register(ctx, public_address, public_port, redis_url, redis_password, hub_discovery_url, island_id, island_name):
    """Register this node as a hub."""
    register_hub_command(
        ctx, public_address, public_port, redis_url, hub_discovery_url, redis_password, island_id, island_name
    )


@hub.command(
    epilog="""Examples:

  aitbc node hub unregister

  aitbc node hub unregister --redis-url redis://localhost:6379"""
)
@click.option(
    "--redis-url",
    default=None,
    help="Redis URL for persistence (default: redis_url config / REDIS_URL env, else redis://localhost:6379)",
)
@click.option("--redis-password", default=None, help="Redis password (or REDIS_PASSWORD env) if the URL has none")
@click.option("--hub-discovery-url", default="hub.aitbc.invalid", help="DNS hub discovery URL")
@click.option("--island-id", "island_id", default=None, help="Island ID (default: ISLAND_ID env)")
@click.option("--island-name", "island_name", default=None, help="Island name (default: ISLAND_NAME env, else 'default')")
@click.pass_context
def unregister(ctx, redis_url, redis_password, hub_discovery_url, island_id, island_name):
    """Unregister this node as a hub."""
    unregister_hub_command(ctx, redis_url, hub_discovery_url, redis_password, island_id, island_name)


@hub.command(
    epilog="""Examples:

  aitbc node hub list-hubs

  aitbc node hub list-hubs --redis-url redis://localhost:6379"""
)
@click.option(
    "--redis-url",
    default=None,
    help="Redis URL for persistence (default: redis_url config / REDIS_URL env, else redis://localhost:6379)",
)
@click.option("--redis-password", default=None, help="Redis password (or REDIS_PASSWORD env) if the URL has none")
@click.pass_context
def list_hubs(ctx, redis_url, redis_password):
    """List all registered hubs from Redis."""
    list_hubs_command(ctx, redis_url, redis_password)


# Bridge group
@node.group(
    epilog="""Examples:

  aitbc node bridge list-bridges

  aitbc node bridge request --target-island-id island-2"""
)
def bridge():
    """Manage bridge connections between islands and approve or reject bridge requests."""
    pass


@bridge.command(
    epilog="""Examples:

  aitbc node bridge request --target-island-id island-2"""
)
@click.option("--target-island-id", "target_island_id", required=True, help="The Target island id.")
@click.pass_context
def request(ctx, target_island_id):
    """Request a bridge to another island."""
    request_bridge_command(ctx, target_island_id)


@bridge.command(
    epilog="""Examples:

  aitbc node bridge approve --request-id req-123 --approving-node-id node-1"""
)
@click.option("--request-id", "request_id", required=True, help="The Request id.")
@click.option("--approving-node-id", "approving_node_id", required=True, help="The Approving node id.")
@click.pass_context
def approve(ctx, request_id, approving_node_id):
    """Approve a bridge request from another island."""
    approve_bridge_command(ctx, request_id, approving_node_id)


@bridge.command(
    epilog="""Examples:

  aitbc node bridge reject --request-id req-123

  aitbc node bridge reject --request-id req-123 --reason 'not authorized'"""
)
@click.option("--request-id", "request_id", required=True, help="The Request id.")
@click.option("--reason", help="Rejection reason")
@click.pass_context
def reject(ctx, request_id, reason):
    """Reject a bridge request from another island."""
    reject_bridge_command(ctx, request_id, reason)


@bridge.command(
    epilog="""Examples:

  aitbc node bridge list-bridges"""
)
@click.pass_context
def list_bridges(ctx):
    """List all bridge connections and their current status."""
    list_bridges_command(ctx)


# Mempool dead-letter group (#4884)
@node.group(
    epilog="""Examples:

  aitbc node mempool dead-letter

  aitbc node mempool requeue <tx_hash> --confirm"""
)
def mempool():
    """Inspect and recover mempool abort-requeue dead-letter rows."""
    pass


@mempool.command(
    name="dead-letter",
    epilog="""Examples:

  aitbc node mempool dead-letter

  aitbc node mempool dead-letter --chain-id ait-mainnet --limit 50""",
)
@click.option("--chain-id", "chain_id", default=None, help="Chain id (defaults to the node's own chain)")
@click.option("--limit", type=click.IntRange(min=1, max=1000), default=200, help="Maximum rows to list")
@click.option("--node-url", default=None, help="Node RPC URL (default: context rpc_url or http://localhost:8202)")
@click.pass_context
def dead_letter(ctx, chain_id, limit, node_url):
    """List dead-lettered requeue rows — read-only inspect."""
    dead_letter_command(ctx, chain_id, limit, node_url)


@mempool.command(
    epilog="""Examples:

  aitbc node mempool requeue <tx_hash> --confirm

  aitbc node mempool requeue <tx_hash> --chain-id ait-mainnet --confirm""",
)
@click.argument("tx_hash")
@click.option("--chain-id", "chain_id", default=None, help="Chain id (defaults to the node's own chain)")
@click.option("--node-url", default=None, help="Node RPC URL (default: context rpc_url or http://localhost:8202)")
@click.option(
    "--confirm",
    is_flag=True,
    help="Required acknowledgement — the tx returns to the requeue outbox for normal admission",
)
@click.pass_context
def requeue(ctx, tx_hash, chain_id, node_url, confirm):
    """Requeue one dead-lettered tx back to the outbox (needs --confirm)."""
    requeue_command(ctx, tx_hash, chain_id, node_url, confirm)


@mempool.command(
    epilog="""Examples:

  aitbc node mempool seed <tx_hash> --confirm

  aitbc node mempool seed <tx_hash> --content '{"type":"TRANSFER",...}' --confirm

  aitbc node mempool seed <tx_hash> --error 'drill induction' --confirm""",
)
@click.argument("tx_hash")
@click.option(
    "--content",
    "content_json",
    default=None,
    help="JSON tx payload to park (default: resolve from the node's pending mempool or sealed tx)",
)
@click.option("--chain-id", "chain_id", default=None, help="Chain id (defaults to the node's own chain)")
@click.option("--node-url", default=None, help="Node RPC URL (default: context rpc_url or http://localhost:8202)")
@click.option("--error", "error_label", default=None, help="Label stored as the row's last_error")
@click.option(
    "--confirm",
    is_flag=True,
    help="Required acknowledgement — the row enters the requeue outbox for normal admission retries",
)
@click.pass_context
def seed(ctx, tx_hash, content_json, chain_id, node_url, error_label, confirm):
    """Seed a requeue-outbox row — sandbox DLQ drills only, node must enable it (#4962)."""
    seed_command(ctx, tx_hash, content_json, chain_id, node_url, confirm, error_label)


# Chain group
@node.group(
    epilog="""Examples:

  aitbc node chain list-chains

  aitbc node chain start --chain-id side-1"""
)
def chain():
    """Start, stop, and list parallel chain instances on the node."""
    pass


@chain.command(
    epilog="""Examples:

  aitbc node chain start --chain-id side-1

  aitbc node chain start --chain-id side-1 --chain-type micro"""
)
@click.option("--chain-id", "chain_id", required=True, help="The Chain id.")
@click.option("--chain-type", type=click.Choice(["bilateral", "micro"]), default="micro", help="Chain type")
@click.option("--node-url", default=None, help="Node RPC URL (default: context rpc_url or http://localhost:8202)")
@click.pass_context
def start(ctx, chain_id, chain_type, node_url):
    """Start a new parallel chain instance on the node."""
    start_chain_command(ctx, chain_id, chain_type, node_url)


@chain.command(
    epilog="""Examples:

  aitbc node chain stop --chain-id side-1"""
)
@click.option("--chain-id", "chain_id", required=True, help="The Chain id.")
@click.option("--node-url", default=None, help="Node RPC URL (default: context rpc_url or http://localhost:8202)")
@click.pass_context
def stop(ctx, chain_id, node_url):
    """Stop a running parallel chain instance on the node."""
    stop_chain_command(ctx, chain_id, node_url)


@chain.command(
    epilog="""Examples:

  aitbc node chain list-chains"""
)
@click.pass_context
def list_chains(ctx):
    """List all currently active chain instances."""
    list_chains_command(ctx)


__all__ = ["node"]
