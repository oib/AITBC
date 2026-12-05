"""Network commands for AITBC CLI"""

import os
import subprocess
import time
from typing import Any
from urllib.parse import urlparse

import click
import requests

from aitbc.config.hub import normalize_hub_base
from aitbc.exceptions import AITBCError

from ..utils import output, warning
from ..utils.error_handling import CLIError, abort
from ..utils.http_client import AITBCHTTPClient, NetworkError, get_logger, http_error_detail

logger = get_logger(__name__)

# Expected failure surface for the RPC-command fallbacks below (#1860):
# aitbc/CLI error hierarchies, requests transport, and data-shape builtins.
_NETWORK_ERRORS = (
    AITBCError,
    CLIError,
    OSError,
    ArithmeticError,
    ValueError,
    KeyError,
    TypeError,
    AttributeError,
    RuntimeError,
    requests.RequestException,
)


def get_default_node_id() -> str | None:
    """Get default node ID from environment file"""
    # Try to read from /etc/aitbc/node.env
    env_file = "/etc/aitbc/node.env"
    if os.path.exists(env_file):
        try:
            with open(env_file) as f:
                for line in f:
                    line = line.strip()
                    if line.startswith("NODE_ID="):
                        return line.split("=", 1)[1].strip()
        except (OSError, ValueError):
            logger.debug("Failed to read /etc/aitbc/node.env", exc_info=True)
            pass
    # Fallback to environment variable
    return os.getenv("NODE_ID")


def get_default_chain_id() -> str | None:
    """Get default chain ID from environment file"""
    # Try to read from /etc/aitbc/node.env
    env_file = "/etc/aitbc/node.env"
    if os.path.exists(env_file):
        try:
            with open(env_file) as f:
                for line in f:
                    line = line.strip()
                    if line.startswith("SUPPORTED_CHAINS="):
                        # SUPPORTED_CHAINS can be comma-separated, take first
                        chains = line.split("=", 1)[1].strip()
                        return chains.split(",")[0].strip()
        except (OSError, ValueError):
            logger.debug("Failed to read /etc/aitbc/node.env", exc_info=True)
            pass
    # Fallback to environment variable
    return os.getenv("SUPPORTED_CHAINS")


@click.group(
    epilog="""Examples:

  aitbc network status

  aitbc network peers"""
)
def network():
    """Manage peer connectivity, network synchronization, subscriptions, and heartbeats."""
    pass


@network.command(
    epilog="""Examples:

  aitbc network status

  aitbc network status --rpc-url http://localhost:8202"""
)
@click.option("--rpc-url", default="http://localhost:8202", help="Blockchain RPC URL")
@click.pass_context
def status(ctx, rpc_url):
    """Check the current network and peer connectivity status."""
    try:
        http_client = AITBCHTTPClient(base_url=rpc_url, timeout=10)
        status = http_client.get("/rpc/network-info")
        output(status, ctx.obj.get("output_format", "table"), title="Network Status")
    except NetworkError:
        # Fallback to simulated data if RPC endpoint not available
        status = {
            "network_status": "simulated",
            "connected_peers": 0,
            "block_height": 0,
            "message": "RPC endpoint not available - showing simulated status",
        }
        output(status, ctx.obj.get("output_format", "table"), title="Network Status (Simulated)")
    except _NETWORK_ERRORS as e:
        abort(ctx, f"Error getting network status: {e}", from_exception=e)


@network.command(
    epilog="""Examples:

  aitbc network peers

  aitbc network peers --rpc-url http://localhost:8202"""
)
@click.option("--rpc-url", default="http://localhost:8202", help="Blockchain RPC URL")
@click.pass_context
def peers(ctx, rpc_url):
    """List connected peers and basic peer information."""
    try:
        http_client = AITBCHTTPClient(base_url=rpc_url, timeout=10)
        # #2417: peers come from the gossip backend's own peer_status(), not
        # the join-bootstrap /rpc/network-info payload.
        peers = http_client.get("/rpc/gossip/peers")
        output(peers, ctx.obj.get("output_format", "table"), title="Connected Peers")
    except NetworkError:
        # Fallback to simulated data if RPC endpoint not available
        peers = {
            "status": "simulated",
            "peers": [],
            "count": 0,
            "configured": 0,
            "message": "RPC endpoint not available - showing simulated peers",
        }
        output(peers, ctx.obj.get("output_format", "table"), title="Connected Peers (Simulated)")
    except _NETWORK_ERRORS as e:
        abort(ctx, f"Error listing peers: {e}", from_exception=e)


@network.command(
    epilog="""Examples:

  aitbc network test --peer node-1

  aitbc network test --peer node-1 --rpc-url http://localhost:8202"""
)
@click.option("--peer", required=True, help="Peer address to test")
@click.option("--rpc-url", default=None, help="Blockchain RPC URL")
@click.pass_context
def test(ctx, peer, rpc_url):
    """Test connectivity to a specific peer address.

    By default the command probes the peer's public API gateway at
    https://<peer>/health. If an explicit --rpc-url is given, it probes that
    base URL's /health endpoint instead.
    """
    try:
        base_url = rpc_url
        if not base_url:
            base_url = normalize_hub_base(peer) or f"https://{peer}"
        url = f"{base_url}/health"
        resp = requests.get(url, timeout=10)
        resp.raise_for_status()
        try:
            body: dict[str, Any] = resp.json()
        except (RecursionError, ValueError, TypeError):
            body = {"status": resp.text.strip()}
        body["peer"] = peer
        body["endpoint"] = url
        output(body, ctx.obj.get("output_format", "table"), title=f"Connectivity Test: {peer}")
    except requests.RequestException as e:
        abort(ctx, f"Network error: {e}", from_exception=e)
    except _NETWORK_ERRORS as e:
        abort(ctx, f"Error testing connectivity: {e}", from_exception=e)


@network.command(
    epilog="""Examples:

  aitbc network force-sync --peer-url http://node2.example.net:8006

  aitbc network force-sync --peer-url http://node2.example.net:8006 --admin-private-key 0xAdmin..."""
)
@click.option("--rpc-url", default="http://localhost:8202", help="Blockchain RPC URL")
@click.option("--peer-url", required=True, help="Peer base URL to import the chain from")
@click.option("--admin-private-key", required=True, help="Bridge admin private key hex for the destructive-op signature")
@click.option("--admin-address", default=None, help="Admin address (defaults to address derived from --admin-private-key)")
@click.pass_context
def force_sync(ctx, rpc_url, peer_url, admin_private_key, admin_address):
    """Force the local node to wipe and re-import its chain from a peer."""
    from datetime import UTC, datetime
    import secrets

    from ..config import get_config
    from .bridge import _derive_address, _sign_dict

    admin_address = admin_address or _derive_address(admin_private_key)
    payload = {
        "peer_url": peer_url,
        "admin_address": admin_address,
        "issued_at": datetime.now(UTC).isoformat(),
        "nonce": secrets.token_hex(16),
    }
    try:
        http_client = AITBCHTTPClient(base_url=rpc_url, timeout=60, api_key=get_config().blockchain_rpc_api_key)
        # Bind the signature to this node so a captured payload cannot be
        # replayed against a different node or chain.
        try:
            info = http_client.get("/rpc/network-info")
            if isinstance(info, dict):
                if info.get("node_id") not in (None, "unknown"):
                    payload["target_node_id"] = info["node_id"]
                if info.get("chain_id"):
                    payload["target_chain_id"] = info["chain_id"]
        # optional metadata probe: the unsigned payload still works
        except Exception:  # noqa: BLE001,S110
            pass
        payload["admin_signature"] = _sign_dict(admin_private_key, payload)
        result = http_client.post("/rpc/force-sync", json=payload)
        output(result, ctx.obj.get("output_format", "table"), title="Force Sync")
    except NetworkError as e:
        abort(ctx, f"Network error: {e}", from_exception=e)
    except _NETWORK_ERRORS as e:
        abort(ctx, f"Error forcing sync: {e}", from_exception=e)


@network.command(
    epilog="""Examples:

  aitbc network subscribe

  aitbc network subscribe --node-id node-1 --chain-id ait-mainnet --duration 600"""
)
@click.option("--node-id", help="Unique identifier for this follower node (default: from NODE_ID in /etc/aitbc/node.env)")
@click.option(
    "--transport",
    default="websocket",
    type=click.Choice(["websocket", "http", "redis"]),
    help="Transport method for block delivery",
)
@click.option("--chain-id", help="Chain ID to subscribe to (default: from SUPPORTED_CHAINS in /etc/aitbc/node.env)")
@click.option("--duration", type=int, default=300, help="Lease duration in seconds (default: 300)")
@click.option(
    "--rpc-url",
    default=None,
    help="Blockchain RPC URL (default: the hub RPC — leases live in the hub's lease store)",
)
@click.pass_context
def subscribe(ctx, node_id, transport, chain_id, duration, rpc_url):
    """Register this node as a follower for block subscription."""
    if not node_id:
        node_id = get_default_node_id()
        if not node_id:
            abort(ctx, "node-id is required. Set NODE_ID in /etc/aitbc/node.env or use --node-id option")

    if not chain_id:
        chain_id = get_default_chain_id()
        if not chain_id:
            abort(ctx, "chain-id is required. Set SUPPORTED_CHAINS in /etc/aitbc/node.env or use --chain-id option")

    try:
        from ..config import get_config

        http_client = AITBCHTTPClient(
            base_url=rpc_url or _hub_rpc_url(), timeout=10, api_key=get_config().blockchain_rpc_api_key
        )
        subscription_data = {"node_id": node_id, "transport": transport, "chain_id": chain_id, "duration": duration}
        result = http_client.post("/rpc/subscribe", json=subscription_data)
        output(result, ctx.obj.get("output_format", "table"), title="Subscription Registered")
    except NetworkError as e:
        abort(ctx, f"Network error: {e}", from_exception=e)
    except _NETWORK_ERRORS as e:
        abort(ctx, f"Error registering subscription: {e}", from_exception=e)


@network.command(
    epilog="""Examples:

  aitbc network heartbeat

  aitbc network heartbeat --node-id node-1 --duration 300"""
)
@click.option("--node-id", help="Subscriber node ID (default: from NODE_ID in /etc/aitbc/node.env)")
@click.option("--duration", type=int, help="Additional lease duration in seconds")
@click.option(
    "--rpc-url",
    default=None,
    help="Blockchain RPC URL (default: the hub RPC — the lease being extended lives in the hub's lease store)",
)
@click.pass_context
def heartbeat(ctx, node_id, duration, rpc_url):
    """Send a heartbeat to extend a subscription lease."""
    if not node_id:
        node_id = get_default_node_id()
        if not node_id:
            abort(ctx, "node-id is required. Set NODE_ID in /etc/aitbc/node.env or use --node-id option")

    try:
        from ..config import get_config

        http_client = AITBCHTTPClient(
            base_url=rpc_url or _hub_rpc_url(), timeout=10, api_key=get_config().blockchain_rpc_api_key
        )
        heartbeat_data = {"node_id": node_id, "duration": duration}
        result = http_client.post("/rpc/heartbeat", json=heartbeat_data)
        output(result, ctx.obj.get("output_format", "table"), title="Lease Extended")
    except NetworkError as e:
        abort(ctx, f"Network error: {http_error_detail(e) or e}", from_exception=e)
    except _NETWORK_ERRORS as e:
        abort(ctx, f"Error extending lease: {e}", from_exception=e)


def _hub_rpc_url() -> str:
    """Return a public hub RPC URL for network-wide queries."""
    from ..config import get_config

    config = get_config()
    hub = config.hub_discovery_url or "hub.aitbc.invalid"
    return normalize_hub_base(hub) or hub


@network.command(
    epilog="""Examples:

  aitbc network lease-status

  aitbc network lease-status --node-id node-1"""
)
@click.option("--node-id", help="Subscriber node ID (default: from NODE_ID in /etc/aitbc/node.env)")
@click.option("--rpc-url", default=None, help="Blockchain RPC URL")
@click.pass_context
def lease_status(ctx, node_id, rpc_url):
    """Check the current lease status for a subscriber."""
    if not node_id:
        node_id = get_default_node_id()
        if not node_id:
            abort(ctx, "node-id is required. Set NODE_ID in /etc/aitbc/node.env or use --node-id option")

    try:
        # Lease/subscriber reads are peer-key gated (#1936) — send the
        # configured blockchain RPC key (fleet key or issued join key).
        from ..config import get_config

        api_key = (ctx.obj or {}).get("api_key") or get_config().blockchain_rpc_api_key
        http_client = AITBCHTTPClient(base_url=rpc_url or _hub_rpc_url(), timeout=10, api_key=api_key)
        result = http_client.get(f"/rpc/lease/{node_id}")
        output(result, ctx.obj.get("output_format", "table"), title="Lease Status")
    except NetworkError as e:
        abort(ctx, f"Network error: {e}", from_exception=e)
    except _NETWORK_ERRORS as e:
        abort(ctx, f"Error checking lease status: {e}", from_exception=e)


@network.command(
    epilog="""Examples:

  aitbc network subscribers

  aitbc network subscribers --chain-id ait-mainnet"""
)
@click.option("--chain-id", help="Filter by chain ID")
@click.option("--rpc-url", default=None, help="Blockchain RPC URL")
@click.pass_context
def subscribers(ctx, chain_id, rpc_url):
    """List all active subscribers, optionally filtered by chain."""
    try:
        # Peer-key gated since #1936 — see lease_status above.
        from ..config import get_config

        api_key = (ctx.obj or {}).get("api_key") or get_config().blockchain_rpc_api_key
        http_client = AITBCHTTPClient(base_url=rpc_url or _hub_rpc_url(), timeout=10, api_key=api_key)
        params = {"chain_id": chain_id} if chain_id else {}
        result = http_client.get("/rpc/subscribers", params=params)
        output(result, ctx.obj.get("output_format", "table"), title="Active Subscribers")
    except NetworkError as e:
        abort(ctx, f"Network error: {e}", from_exception=e)
    except _NETWORK_ERRORS as e:
        abort(ctx, f"Error listing subscribers: {e}", from_exception=e)


_PromSamples = dict[str, list[tuple[dict[str, str], float]]]


def _scrape_prom(url: str, timeout: int) -> _PromSamples:
    """Fetch a Prometheus text endpoint and index its samples by metric name.

    The shared AITBCHTTPClient always calls .json() on the response, so it
    cannot read /metrics. Scrape it directly instead.
    """
    resp = requests.get(url, timeout=timeout)
    resp.raise_for_status()
    samples: _PromSamples = {}
    for raw in resp.text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        name, _, rest = line.partition("{")
        if rest:
            labelstr, _, valstr = rest.partition("}")
            labels = {}
            for part in labelstr.split(","):
                key, _, val = part.partition("=")
                if key:
                    labels[key.strip()] = val.strip().strip('"')
        else:
            name, _, valstr = line.partition(" ")
            labels = {}
        try:
            value = float(valstr.strip())
        except ValueError:
            continue
        samples.setdefault(name.strip(), []).append((labels, value))
    return samples


def _sample_map(samples: _PromSamples, metric: str, label: str) -> dict[str, float]:
    """Collapse one labelled metric into {label_value: sample_value}."""
    return {lbls[label]: val for lbls, val in samples.get(metric, []) if label in lbls}


def _sample_total(samples: _PromSamples, metric: str) -> float:
    return sum(val for _, val in samples.get(metric, []))


def _gossip_peer_rows(
    validators: list[dict[str, Any]],
    accepted: dict[str, float],
    live: dict[str, float],
    have_gauge: bool,
) -> list[dict[str, Any]]:
    """One row per advertised validator, plus authenticated non-validators."""

    def _is_connected(address: str) -> bool:
        if have_gauge:
            return live.get(address, 0) > 0
        return accepted.get(address, 0) > 0

    peer_rows = []
    for validator in validators:
        address = validator.get("address", "")
        peer_rows.append(
            {
                "address": address,
                "stake": validator.get("stake", ""),
                "connected": "yes" if _is_connected(address) else "no",
                "open": int(live.get(address, 0)) if have_gauge else "-",
                "auth_ok": int(accepted.get(address, 0)),
            }
        )

    # Peers that authenticated but are not in the advertised validator set.
    known = {validator.get("address") for validator in validators}
    for address in sorted(set(accepted) | set(live)):
        if address not in known:
            peer_rows.append(
                {
                    "address": address,
                    "stake": "(not a validator)",
                    "connected": "yes" if _is_connected(address) else "no",
                    "open": int(live.get(address, 0)) if have_gauge else "-",
                    "auth_ok": int(accepted.get(address, 0)),
                }
            )
    return peer_rows


def _gossip_report(
    fmt: str,
    summary: dict[str, Any],
    peer_rows: list[dict[str, Any]],
    rejections: list[dict[str, Any]],
    samples: _PromSamples,
    topics: bool,
) -> None:
    """Emit the gossip report: one JSON payload, or separate tables per section."""
    if fmt == "json":
        payload: dict[str, Any] = {"summary": summary, "peers": peer_rows, "auth_rejections": rejections}
        if topics:
            payload["topics"] = _sample_map(samples, "blockchain_gossip_messages_published_total", "topic")
        output(payload, fmt, title="Gossip Status")
        return

    output(summary, fmt, title="Gossip Status")
    if peer_rows:
        output(peer_rows, fmt, title="Gossip Peers (inbound)")
    if rejections:
        output(rejections, fmt, title="Auth Rejections by Reason")
    if topics:
        by_topic = _sample_map(samples, "blockchain_gossip_messages_published_total", "topic")
        rows = [{"topic": topic, "published": int(count)} for topic, count in sorted(by_topic.items())]
        output(rows or [{"topic": "(none)", "published": 0}], fmt, title="Published by Topic")


@network.command(
    epilog="""Examples:

  aitbc network gossip

  aitbc network gossip --rpc-url http://localhost:8202

  aitbc network gossip --topics""",
)
@click.option("--rpc-url", default="http://localhost:8202", help="Blockchain RPC URL")
@click.option("--topics", is_flag=True, help="Also break published message counts down by topic")
@click.pass_context
def gossip(ctx, rpc_url, topics):
    """Show gossip websocket health: which validators have authenticated, and traffic.

    Reports the *inbound* side of gossip - the public `/rpc/gossip/ws`
    endpoint this node serves to its peers - by joining the validator set
    from /rpc/network-info against the auth counters on /metrics.

    A healthy node shows one authenticated peer per *other* validator: a node
    never dials its own websocket, so exactly one validator row is expected to
    read `no`. Two or more mean a peer is not reaching this node.

    This does not cover the node process's *outbound* mesh links. Those live in
    aitbc-blockchain-node, which serves no HTTP endpoint; check them with
    the companion operations fleet-config check, which reads GOSSIP_MESH_PEER_URLS
    from the running process.
    """
    fmt = ctx.obj.get("output_format", "table")
    try:
        http_client = AITBCHTTPClient(base_url=rpc_url, timeout=10)
        info = http_client.get("/rpc/network-info")
    except NetworkError as e:
        abort(ctx, f"Could not reach the RPC at {rpc_url}: {e}", from_exception=e)
    except _NETWORK_ERRORS as e:
        abort(ctx, f"Error getting network info: {e}", from_exception=e)

    try:
        samples = _scrape_prom(f"{rpc_url.rstrip('/')}/metrics", 10)
    except _NETWORK_ERRORS as e:
        abort(ctx, f"Error scraping {rpc_url}/metrics: {e}", from_exception=e)

    accepted = _sample_map(samples, "blockchain_gossip_auth_accepted_total", "address")
    rejected = _sample_map(samples, "blockchain_gossip_auth_rejected_total", "reason")
    live = _sample_map(samples, "blockchain_gossip_authenticated_connections", "address")

    # Prefer the liveness gauge. It only exists on nodes running a build that
    # has it; on older ones fall back to the auth counter, which answers the
    # weaker question "did this peer ever authenticate since the RPC started".
    have_gauge = "blockchain_gossip_authenticated_connections" in samples
    basis = "live connections" if have_gauge else "auth counters (no liveness gauge on this node)"

    validators = info.get("validators") or []
    peer_rows = _gossip_peer_rows(validators, accepted, live, have_gauge)

    connected = sum(1 for row in peer_rows if row["connected"] == "yes")
    expected = max(len(validators) - 1, 0)

    # Counters are cumulative since the RPC started, so a fresh restart reads
    # zero for peers that are perfectly healthy and have simply not redialled
    # yet. Report the uptime alongside so a zero can be read correctly.
    started = _sample_total(samples, "process_start_time_seconds")
    rpc_uptime = int(time.time() - started) if started else None

    summary = {
        "node_id": info.get("node_id"),
        "chain_id": info.get("chain_id"),
        "gossip_websocket_url": info.get("gossip_websocket_url"),
        "auth_required": info.get("gossip_auth_required"),
        "validators": len(validators),
        "peers_connected": connected,
        "peers_expected": expected,
        "basis": basis,
        "rpc_uptime_seconds": rpc_uptime,
        "open_connections": int(_sample_total(samples, "blockchain_gossip_open_connections")) if have_gauge else "-",
        "auth_failures": int(_sample_total(samples, "blockchain_gossip_auth_rejected_total")),
        "rate_limited": int(_sample_total(samples, "blockchain_gossip_rate_limited_total")),
        "oversized_dropped": int(_sample_total(samples, "blockchain_gossip_oversized_message_total")),
        "messages_published": int(_sample_total(samples, "blockchain_gossip_messages_published_total")),
        "verdict": "ok" if connected >= expected else "degraded",
    }

    rejections = [{"reason": reason, "count": int(count)} for reason, count in sorted(rejected.items())]

    _gossip_report(fmt, summary, peer_rows, rejections, samples, topics)


def _set_env_value(env_file: str, key: str, value: str) -> bool:
    """Update a KEY=VALUE line in an env file, preserving comments and order.

    Returns True if the file was changed, False otherwise.
    """
    changed = False
    new_lines: list[str] = []
    found = False
    try:
        with open(env_file) as f:
            lines = f.readlines()
    except FileNotFoundError:
        return False

    for line in lines:
        stripped = line.strip()
        if stripped.startswith(f"{key}=") or stripped.startswith(f"{key} "):
            new_lines.append(f"{key}={value}\n")
            found = True
            changed = True
        else:
            new_lines.append(line)

    if not found:
        new_lines.append(f"{key}={value}\n")
        changed = True

    with open(env_file, "w") as f:
        f.writelines(new_lines)
    return changed


def _derive_sync_urls(url: str) -> dict[str, str]:
    """Derive the env variable values needed for a new sync source URL.

    Two adjacent variables use opposite conventions, so they are derived
    separately rather than shared:

    * ``BLOCKCHAIN_RPC_URL`` and ``DEFAULT_PEER_RPC_URL`` are bare origins --
      every consumer appends its own ``/rpc/...`` path, and nothing strips a
      trailing ``/rpc``. A value ending in ``/rpc`` produces ``/rpc/rpc/...``
      requests, which 404.
    * ``HUB_BLOCKCHAIN_RPC_URL`` carries the ``/rpc`` suffix, matching the
      default built in ``config.py`` (``https://<hub_discovery_url>/rpc``).
    """
    parsed = urlparse(url)
    if not parsed.scheme or not parsed.netloc:
        raise ValueError(f"Invalid URL: {url}")

    # #2800: netloc keeps any user:pass@ userinfo — persisting it would write
    # the credential into the node env file AND echo it in `updated`. Strip
    # userinfo before deriving; rsplit keeps brackets/port intact.
    if "@" in parsed.netloc:
        warning("userinfo (user:pass@) in --url is not persisted; credentials must not be stored in env files")
    netloc = parsed.netloc.rsplit("@", 1)[-1]

    # Base origin. Keep any path prefix the user gave, but drop a trailing
    # /rpc segment so either form of the hub URL is accepted.
    path = parsed.path.rstrip("/")
    if path.endswith("/rpc"):
        path = path[: -len("/rpc")]
    base = f"{parsed.scheme}://{netloc}{path}".rstrip("/")

    # Discovery hostname: just the host (no scheme, no port).
    host = parsed.hostname or parsed.netloc
    if not host:
        raise ValueError(f"Could not determine host from URL: {url}")

    return {
        "DEFAULT_PEER_RPC_URL": base,
        "HUB_BLOCKCHAIN_RPC_URL": f"{base}/rpc",
        "BLOCKCHAIN_RPC_URL": base,
        "HUB_DISCOVERY_URL": host,
    }


@network.command(
    name="set-sync-source",
    epilog="""Examples:

  aitbc network set-sync-source --url https://hub.example.net

  aitbc network set-sync-source --url https://node2.example.net --env-file /etc/aitbc/aitbc-blockchain-node.env --no-restart""",
)
@click.option("--url", "sync_url", required=True, help="New sync source URL (https:// or http://).")
@click.option(
    "--env-file",
    "env_file",
    default="/etc/aitbc/node.env",
    help="Environment file to update.",
)
@click.option(
    "--restart/--no-restart",
    "restart",
    default=True,
    help="Restart the blockchain node services after updating the env file.",
)
@click.pass_context
def set_sync_source(ctx: click.Context, sync_url: str, env_file: str, restart: bool):
    """Edit node.env and restart the blockchain node with a new sync source."""
    try:
        values = _derive_sync_urls(sync_url)
    except ValueError as exc:
        abort(ctx, str(exc))

    if not os.path.exists(env_file):
        abort(ctx, f"Environment file not found: {env_file}")

    if not os.access(env_file, os.W_OK):
        # Try to make it writable if we are root and it is owned by aitbc.
        try:
            os.chmod(env_file, 0o600)
        except OSError as exc:
            abort(ctx, f"Cannot write to {env_file}: {exc}")

    updated: list[str] = []
    for key, value in values.items():
        if _set_env_value(env_file, key, value):
            updated.append(f"{key}={value}")

    if not updated:
        output({"message": "No changes were needed.", "env_file": env_file}, ctx.obj.get("output_format", "table"))
        return

    result: dict[str, Any] = {
        "env_file": env_file,
        "updated": updated,
        "restart": restart,
    }

    if restart:
        result.update(_restart_blockchain_services())

    output(result, ctx.obj.get("output_format", "table"), title="Sync Source Updated")


def _restart_blockchain_services() -> dict[str, Any]:
    """Restart each blockchain unit independently (#4075).

    A single ``systemctl restart a b c`` fails wholesale when any unit is
    absent (e.g. aitbc-blockchain-p2p is not installed on every deployment),
    reporting an error even though the units that do exist restarted fine.
    Units are probed via LoadState first; absent ones are skipped, and
    per-unit restart failures are reported by name.
    """
    services = ["aitbc-blockchain-node", "aitbc-blockchain-p2p", "aitbc-blockchain-rpc"]
    restarted: list[str] = []
    skipped: list[str] = []
    failures: dict[str, str] = {}
    for service in services:
        probe = subprocess.run(
            ["systemctl", "show", "-p", "LoadState", "--value", service],
            capture_output=True,
            text=True,
        )
        if probe.returncode != 0 or (probe.stdout or "").strip() != "loaded":
            skipped.append(service)
            continue
        try:
            subprocess.run(
                ["systemctl", "restart", service],
                check=True,
                capture_output=True,
                text=True,
            )
            restarted.append(service)
        except subprocess.CalledProcessError as exc:
            failures[service] = (exc.stderr or "").strip() or f"exit {exc.returncode}"
    result: dict[str, Any] = {"services_restarted": restarted}
    if skipped:
        result["services_skipped"] = skipped
    if failures:
        result["status"] = "error"
        result["error"] = failures
    elif restarted:
        result["status"] = "ok"
    else:
        result["status"] = "error"
        result["error"] = "no blockchain services are installed on this host"
    return result
