"""
Multi-chain management commands for parallel chains.
"""

import click

from aitbc_cli.utils import error, output, success
from aitbc_cli.utils.http_client import NetworkError, http_error_detail


def _rpc_client_for(ctx, node_url):
    """Blockchain-RPC client for chain lifecycle calls.

    ``node_url`` wins; otherwise the node group's usual resolution
    (``ctx.obj['rpc_url']`` → localhost:8202). The configured
    ``BLOCKCHAIN_RPC_API_KEY`` rides along via ``_rpc_client``.
    """
    from .bridge import _get_rpc_url, _rpc_client

    rpc_url = node_url or _get_rpc_url(ctx)
    return rpc_url, _rpc_client(rpc_url)


def start_chain_command(ctx, chain_id, chain_type, node_url=None):
    """Start a secondary chain via the node's ``POST /rpc/chains/start``.

    Backed by the MultiChainManager (v0.6.4) — the same surface
    ``aitbc blockchain start`` uses; this is the ``node chain`` spelling.
    """
    rpc_url, client = _rpc_client_for(ctx, node_url)
    try:
        result = client.post("/rpc/chains/start", json={"chain_id": chain_id, "chain_type": chain_type})
    except NetworkError as e:
        error(f"Cannot reach node at {rpc_url}: {http_error_detail(e) or e}")
        raise click.Abort() from e
    finally:
        client.close()

    if result.get("success"):
        success(f"Chain {chain_id} started successfully")
    else:
        error(f"Failed to start chain {chain_id}: {result.get('message', 'unknown error')}")
        raise click.Abort()


def stop_chain_command(ctx, chain_id, node_url=None):
    """Stop a secondary chain via the node's ``POST /rpc/chains/stop``."""
    rpc_url, client = _rpc_client_for(ctx, node_url)
    try:
        result = client.post("/rpc/chains/stop", json={"chain_id": chain_id})
    except NetworkError as e:
        error(f"Cannot reach node at {rpc_url}: {http_error_detail(e) or e}")
        raise click.Abort() from e
    finally:
        client.close()

    if result.get("success"):
        success(f"Chain {chain_id} stopped successfully")
    else:
        error(f"Failed to stop chain {chain_id}: {result.get('message', 'unknown error')}")
        raise click.Abort()


def list_chains_command(ctx):
    """List all active chain instances — live inventory via the multichain
    node configs, same source as ``aitbc node chains``."""
    try:
        import asyncio

        from aitbc_cli.core.config import load_multichain_config
        from aitbc_cli.core.node_client import collect_hosted_chains

        config = load_multichain_config()

        # #2563: per-node failures are collected (not echoed to stdout);
        # unreachable nodes are reported on stderr and named in JSON output.
        all_chains, failures, answered = asyncio.run(collect_hosted_chains(config.nodes))
        unreachable = [nid for nid, _ in failures]
        for nid, err in failures:
            click.echo(f"Error getting chains from node {nid}: {err}", err=True)

        fmt = ctx.obj.get("output", "table")

        if not all_chains:
            if fmt == "json":
                output({"chains": [], "unreachable_nodes": unreachable}, fmt)
            else:
                output("No chains found on any node", fmt)
            if failures and answered == 0:
                # Every queried node failed — an outage, not an empty list.
                # SystemExit (not Abort) so the outer except doesn't re-wrap.
                raise SystemExit(1)
            return

        chains_data = [
            {
                "Node ID": nid,
                "Chain ID": chain.id,
                "Name": chain.name,
                "Status": chain.status.value,
                "Block Height": chain.block_height,
            }
            for nid, chain in all_chains
        ]

        if fmt == "json":
            output({"chains": chains_data, "unreachable_nodes": unreachable}, fmt, title="Active Chains")
        else:
            output(chains_data, fmt, title="Active Chains")

    except Exception as e:
        error(f"Error listing chains: {str(e)}")
        raise click.Abort() from e
