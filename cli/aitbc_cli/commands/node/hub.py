"""
Hub management commands for federated mesh.
"""

import asyncio
import hashlib
import json
import os
import socket
from urllib.parse import urlparse, urlunparse

import click

try:
    from aitbc_cli.utils import error, output, success, warning
except ImportError:
    from aitbc_cli.utils import error, output, success, warning

from .island import _load_validator_public_key


def _resolve_island(island_id: str | None, island_name: str | None, command: str) -> tuple[str, str]:
    """Resolve island identity from flags, then ISLAND_ID/ISLAND_NAME env."""
    resolved_id = island_id or os.getenv("ISLAND_ID")
    if not resolved_id:
        error(f"No island id — pass --island-id or set ISLAND_ID ({command})")
        raise click.Abort()
    resolved_name = island_name or os.getenv("ISLAND_NAME") or "default"
    return resolved_id, resolved_name


def _sanitize_redis_url(url: str) -> str:
    """Remove credentials from a Redis URL before printing it."""
    try:
        parsed = urlparse(url)
        if parsed.username or parsed.password:
            netloc = parsed.hostname or ""
            if parsed.port:
                netloc += f":{parsed.port}"
            return urlunparse((parsed.scheme, netloc, parsed.path, parsed.params, parsed.query, parsed.fragment))
    except (TypeError, ValueError):
        pass
    return url


def _import_hub_backend():
    """Import the blockchain-node hub backend, or name the missing package.

    ``aitbc_chain`` lives in ``apps/blockchain-node/src`` — a service tree
    the CLI venv does not pip-install; ``install-path-packages.sh`` exposes
    it via a path .pth. When even that is absent (minimal hand-built venv,
    PYTHONPATH-less install) report the missing package instead of a bare
    ImportError (#4730 NODE-HUB-REGISTER-IMPORT-1).
    """
    try:
        from aitbc_chain.network.hub_discovery import HubDiscovery
        from aitbc_chain.network.hub_manager import HubManager
    except ImportError as e:
        error(
            f"hub commands need the blockchain-node package (aitbc_chain): {e}. "
            "install-path-packages.sh exposes apps/blockchain-node/src via a .pth; "
            "on a hand-built venv set PYTHONPATH=<repo>/apps/blockchain-node/src"
        )
        raise click.Abort() from e
    return HubDiscovery, HubManager


def _resolve_redis_url(redis_url: str | None, redis_password: str | None = None) -> str:
    """Resolve the Redis URL for hub commands.

    Precedence: ``--redis-url`` > ``redis_url`` config / ``REDIS_URL`` env
    (the fleet ships a credentialed URL in ``/etc/aitbc/blockchain-secrets.env``,
    which ``get_config`` already reads) > ``redis://localhost:6379``.
    ``--redis-password`` / ``REDIS_PASSWORD`` inject credentials into a URL
    that does not already carry a password.
    """
    from aitbc_cli.config import get_config

    url = redis_url or getattr(get_config(), "redis_url", None) or os.environ.get("REDIS_URL") or "redis://localhost:6379"
    password = redis_password or os.environ.get("REDIS_PASSWORD")
    if password:
        parsed = urlparse(url)
        if parsed.password is None:
            host = parsed.hostname or ""
            if parsed.port:
                host = f"{host}:{parsed.port}"
            user = parsed.username or ""
            url = urlunparse(parsed._replace(netloc=f"{user}:{password}@{host}"))
    return url


async def _ping_redis(redis_url: str) -> None:
    """Fail fast with a clean error when Redis is unreachable or rejects AUTH."""
    import redis.asyncio as aioredis
    from redis.exceptions import AuthenticationError, RedisError

    client = aioredis.from_url(redis_url)
    try:
        await client.ping()
    except AuthenticationError as e:
        raise RuntimeError(
            f"Redis authentication failed for {_sanitize_redis_url(redis_url)} — "
            "check --redis-url / REDIS_URL / --redis-password credentials"
        ) from e
    except RedisError as e:
        raise RuntimeError(f"Cannot connect to Redis at {_sanitize_redis_url(redis_url)}: {e}") from e
    finally:
        await client.close()


def register_hub_command(
    ctx,
    public_address,
    public_port,
    redis_url,
    hub_discovery_url,
    redis_password=None,
    island_id=None,
    island_name=None,
):
    """Register this node as a hub"""
    try:
        redis_url = _resolve_redis_url(redis_url, redis_password)
        island_id, island_name = _resolve_island(island_id, island_name, "hub register")

        # Get system hostname
        hostname = socket.gethostname()

        # Validator pubkey feeds node_id derivation and the discovery record;
        # like island join it is not a join-time credential, so a missing
        # keystore warns and continues (#2379).
        public_key_pem = _load_validator_public_key("registering")

        # Generate node_id
        local_address = socket.gethostbyname(hostname)
        local_port = 7070
        content = f"{hostname}:{local_address}:{local_port}:{public_key_pem or ''}"
        node_id = hashlib.sha256(content.encode()).hexdigest()

        # Create HubManager instance
        HubDiscovery, HubManager = _import_hub_backend()

        hub_manager = HubManager(node_id, local_address, local_port, island_id, island_name, redis_url)

        # Register as hub (async). Returns "ok" | "partial" | "fail": the
        # Redis registry row is the authoritative effect; DNS discovery is
        # best-effort advertisement, so its failure is reported as partial
        # success rather than a flat failure (#2760).
        async def register_hub():
            await _ping_redis(redis_url)
            success = await hub_manager.register_as_hub(public_address, public_port)
            if not success:
                return "fail"
            hub_discovery = HubDiscovery(hub_discovery_url, local_port)
            hub_info_dict = {
                "node_id": node_id,
                "address": local_address,
                "port": local_port,
                "island_id": island_id,
                "island_name": island_name,
                "public_address": public_address,
                "public_port": public_port,
                "public_key_pem": public_key_pem,
            }
            dns_success = await hub_discovery.register_hub(hub_info_dict)
            return "ok" if dns_success else "partial"

        result = asyncio.run(register_hub())

        if result in ("ok", "partial"):
            hub_info = {
                "Node ID": node_id,
                "Hostname": hostname,
                "Address": local_address,
                "Port": local_port,
                "Island ID": island_id,
                "Island Name": island_name,
                "Public Address": public_address or "auto-discovered",
                "Public Port": public_port or "auto-discovered",
                "Status": "Registered",
            }

            output(hub_info, ctx.obj.get("output", "table"), title="Hub Registration")
            if result == "partial":
                warning(
                    "Hub registry row persisted, but DNS discovery registration failed — "
                    "the hub is listed by `node hub list` yet may not be discoverable "
                    "until DNS registration succeeds (re-run or check hub-discovery connectivity)"
                )
            success("Successfully registered as hub")
        else:
            error("Failed to register as hub")
            raise click.Abort()

    except click.Abort:
        raise
    except Exception as e:
        error(f"Error registering as hub: {e}")
        raise click.Abort() from e


def unregister_hub_command(ctx, redis_url, hub_discovery_url, redis_password=None, island_id=None, island_name=None):
    """Unregister this node as a hub"""
    try:
        redis_url = _resolve_redis_url(redis_url, redis_password)
        island_id, island_name = _resolve_island(island_id, island_name, "hub unregister")

        hostname = socket.gethostname()

        public_key_pem = _load_validator_public_key("unregistering")

        local_address = socket.gethostbyname(hostname)
        local_port = 7070
        content = f"{hostname}:{local_address}:{local_port}:{public_key_pem or ''}"
        node_id = hashlib.sha256(content.encode()).hexdigest()

        HubDiscovery, HubManager = _import_hub_backend()

        hub_manager = HubManager(node_id, local_address, local_port, island_id, island_name, redis_url)

        async def unregister_hub():
            await _ping_redis(redis_url)
            success = await hub_manager.unregister_as_hub()
            if not success:
                return "fail"
            hub_discovery = HubDiscovery(hub_discovery_url, local_port)
            dns_success = await hub_discovery.unregister_hub(node_id)
            return "ok" if dns_success else "partial"

        result = asyncio.run(unregister_hub())

        if result in ("ok", "partial"):
            hub_info = {"Node ID": node_id, "Status": "Unregistered"}

            output(hub_info, ctx.obj.get("output", "table"), title="Hub Unregistration")
            if result == "partial":
                warning(
                    "Hub registry row removed, but DNS discovery unregistration failed — "
                    "the node may still be advertised by hub-discovery until that call succeeds"
                )
            success("Successfully unregistered as hub")
        else:
            error("Failed to unregister as hub")
            raise click.Abort()

    except click.Abort:
        raise
    except Exception as e:
        error(f"Error unregistering as hub: {e}")
        raise click.Abort() from e


def _decode_redis_key(key) -> str:
    return key.decode() if isinstance(key, bytes) else str(key)


def _hub_info_to_row(hub_info, fallback_id: str) -> dict | None:
    """Normalize one stored hub record to an output row; None when unparsable."""
    try:
        info = json.loads(hub_info) if isinstance(hub_info, (str, bytes)) else hub_info
    except (json.JSONDecodeError, TypeError):
        return None
    if not isinstance(info, dict):
        return None
    return {
        "Hub ID": info.get("node_id") or fallback_id,
        "Island ID": info.get("island_id"),
        "Island Name": info.get("island_name"),
        "Address": info.get("public_address") or info.get("address"),
        "Port": info.get("public_port") or info.get("port"),
    }


async def _collect_hub_key_rows(client) -> list[dict]:
    """Rows from the ``hub:<node_id>`` keys HubManager._persist_hub_registration writes."""
    rows = []
    async for key in client.scan_iter("hub:*"):
        raw = await client.get(key)
        if raw is None:
            continue
        row = _hub_info_to_row(raw, _decode_redis_key(key).removeprefix("hub:"))
        if row is not None:
            rows.append(row)
    return rows


async def _collect_hub_hash_rows(client) -> list[dict]:
    """Rows from the legacy ``hubs`` hash."""
    rows = []
    for hub_id, hub_info_str in (await client.hgetall("hubs")).items():
        row = _hub_info_to_row(hub_info_str, _decode_redis_key(hub_id))
        if row is not None:
            rows.append(row)
    return rows


def list_hubs_command(ctx, redis_url, redis_password=None):
    """List registered hubs from Redis.

    ``HubManager`` persists registrations as JSON strings under ``hub:<node_id>``
    keys (TTL'd); the legacy ``hubs`` hash is read as a fallback source.
    """
    try:
        import redis.asyncio as redis
        from redis.exceptions import AuthenticationError, RedisError
    except ImportError as e:
        error(f"redis package required for hub commands: {e}")
        raise click.Abort() from e

    redis_url = _resolve_redis_url(redis_url, redis_password)

    async def get_hubs():
        client = redis.from_url(redis_url)
        try:
            return await _collect_hub_key_rows(client) + await _collect_hub_hash_rows(client)
        finally:
            await client.close()

    try:
        hubs_data = asyncio.run(get_hubs())
    except AuthenticationError as e:
        error(
            f"Redis authentication failed for {_sanitize_redis_url(redis_url)} — "
            "check --redis-url / REDIS_URL / --redis-password credentials"
        )
        raise click.Abort() from e
    except RedisError as e:
        error(f"Cannot connect to Redis at {_sanitize_redis_url(redis_url)}: {e}")
        raise click.Abort() from e
    except Exception as e:
        error(f"Error listing hubs: {str(e)}")
        raise click.Abort() from e

    if not hubs_data:
        output("No hubs registered", ctx.obj.get("output", "table") if ctx and ctx.obj else "table")
        return

    output(hubs_data, ctx.obj.get("output", "table") if ctx and ctx.obj else "table", title="Registered Hubs")
