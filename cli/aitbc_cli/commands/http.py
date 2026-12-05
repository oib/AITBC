"""Generic HTTP pivot for AITBC CLI.

Calls pre-mapped local AITBC services by name so users and scripts do not
have to remember ports. Any path can be reached with ``aitbc http``; it is
intended for ad-hoc inspection and for automation that talks to several
internal services.
"""

from __future__ import annotations

import json
import re
import sys
from typing import Any, cast

import click

from aitbc.exceptions import CircuitBreakerOpenError, RateLimitError

from ..config import get_config
from ..utils import OUTPUT_FORMAT_OPTION, output
from ..utils.http_client import (
    AITBCHTTPClient,
    NetworkError,
    auth_client_kwargs,
    get_logger,
    http_error_detail,
    http_response_status,
    origin_base_url,
)
from ..utils.output import resolve_output_format

logger = get_logger(__name__)


# Logical service name -> local base URL. These are the documented local
# service ports; they can be overridden with --url. For the hub-only
# services (coordinator-api, agent-coordinator) _service_base() prefers the
# configured hub URL and only falls back to these localhost entries.
_SERVICE_BASES: dict[str, str] = {
    "api-gateway": "http://127.0.0.1:8201",
    "blockchain-event-bridge": "http://127.0.0.1:8205",
    "blockchain-explorer": "http://127.0.0.1:8100",
    "blockchain-rpc": "http://127.0.0.1:8202/rpc",
    "coordinator-api": "http://127.0.0.1:8203",
    "agent-coordinator": "http://127.0.0.1:8107",
    "exchange": "http://127.0.0.1:8106",
    "ffmpeg": "http://127.0.0.1:8230",
    "governance": "http://127.0.0.1:8105",
    "gpu": "http://127.0.0.1:8101",
    "edge": "http://127.0.0.1:8111",
    "ipfs": "http://127.0.0.1:5002",
    "market": "http://127.0.0.1:8102",
    "monitoring": "http://127.0.0.1:8002",
    "pool-hub": "http://127.0.0.1:8210",
    "trading": "http://127.0.0.1:8104",
    "wallet": "http://127.0.0.1:8108",
    "whisper": "http://127.0.0.1:8110",
    "ollama": "http://127.0.0.1:11434",
}


def _configured_service_url(attr: str) -> str | None:
    """A service URL from CLI config, or None when unset/unreadable.

    Config load failures must not break ``http call`` — the localhost
    table remains the fallback, which is correct wherever the service
    actually runs locally (shop/hub).
    """
    try:
        value = getattr(get_config(), attr, "") or ""
    # config failure falls back to localhost
    except Exception as e:  # noqa: BLE001
        logger.debug("config resolution failed for %s: %s", attr, type(e).__name__)
        return None
    return value.rstrip("/") or None


def _service_base(service: str) -> str | None:
    """Effective base URL for a logical service name.

    ``coordinator-api`` and ``agent-coordinator`` are hub-only services —
    on customer/follower nodes the localhost defaults are dead ports, so
    the configured hub URLs win (``coordinator_api_url`` /
    ``agent_coordinator_url``, resolved via ``HUB_DISCOVERY_URL`` by
    ``get_config()``). ``coordinator_api_url`` carries the ``/v1`` mount
    while callers pass ``v1/...`` paths, so it is reduced to the mount
    root — the same convention ``_coordinator_base_url`` uses. The agent
    coordinator keeps its ``/agent`` mount because hub nginx serves the
    whole agent surface under it. Everything else, and either service
    with an empty config, keeps the localhost table.
    """
    if service == "coordinator-api":
        configured = _configured_service_url("coordinator_api_url")
        if configured:
            return configured[:-3] if configured.endswith("/v1") else configured
    elif service == "agent-coordinator":
        configured = _configured_service_url("agent_coordinator_url")
        if configured:
            return configured
    return _SERVICE_BASES.get(service)


def _normalize_service_name(service: str) -> str:
    """Accept systemd-style (aitbc-*) and underscored names."""
    service = service.lower().strip().replace("_", "-")
    if service.startswith("aitbc-"):
        service = service[6:]
    return service


def _resolve_miner_api_key(env_path: str | None = None) -> str | None:
    """Resolve the first miner API key from the on-node env file."""
    try:
        from pathlib import Path

        p = Path(env_path or "/etc/aitbc/aitbc-coordinator-api.env")
        if not p.exists():
            return None
        for line in p.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith(("#", ";")) or "=" not in line:
                continue
            key, value = line.split("=", 1)
            if key.strip() == "MINER_API_KEYS":
                value = value.strip().strip('"').strip("'")
                if value.startswith("["):
                    try:
                        keys = json.loads(value)
                        if isinstance(keys, (list, tuple)) and keys:
                            return str(keys[0])
                    except json.JSONDecodeError:
                        pass
                if value:
                    return value.split(",")[0].strip()
                return None
    except (OSError, RecursionError, ValueError):
        pass
    return None


@click.group(
    epilog="""Examples:

  aitbc http call blockchain-rpc height

  aitbc http call wallet v1/wallets --output json

  aitbc http call coordinator-api v1/jobs --method POST --body '{"limit": 10}'"""
)
def http():
    """Generic HTTP client for local AITBC services."""
    pass


def _request_body_option(body: str | None, body_stdin: bool) -> dict[str, Any] | None:
    """Resolve the ``--body``/``--body-stdin`` request body (#4168)."""
    if body_stdin and body is not None:
        raise click.ClickException("--body and --body-stdin are mutually exclusive")
    if not body_stdin:
        return _json_option(body, "body")
    request_body = _json_option(sys.stdin.read(), "body-stdin")
    if request_body is None:
        raise click.ClickException("--body-stdin requires a JSON object on stdin")
    return request_body


def _json_option(raw: str | None, name: str) -> dict[str, Any] | None:
    if not raw:
        return None
    try:
        return cast(dict[str, Any], json.loads(raw))
    except json.JSONDecodeError as e:
        raise click.ClickException(f"Invalid --{name} JSON: {e}") from e


def _resolve_auth_key(api_key: str | None, auth_kind: str, auth_env: str | None = None) -> str | None:
    """Resolve the configured API key for --auth kinds; --api-key wins."""
    if api_key or auth_kind == "none":
        return None
    try:
        config = get_config()
        if auth_kind == "miner":
            return config.api_key or _resolve_miner_api_key(auth_env)
        if auth_kind == "rpc":
            return config.blockchain_rpc_api_key
        if auth_kind == "trading":
            trading_key = config.trading_api_key
            return trading_key.get_secret_value() if trading_key else None
        if auth_kind == "gpu":
            return config.gpu_api_key
    # config load failure falls back per auth kind
    except Exception as e:  # noqa: BLE001
        logger.debug("auth key config resolution failed for %s: %s", auth_kind, type(e).__name__)
        if auth_kind == "miner":
            return _resolve_miner_api_key(auth_env)
    return None


def _error_response_body(exc: BaseException) -> Any:
    """Return the decoded response body carried inside a wrapped error chain."""
    seen: BaseException | None = exc
    while seen is not None:
        response = getattr(seen, "response", None)
        if response is not None:
            try:
                return response.json()
            except ValueError:
                return response.text
        seen = seen.__cause__ or seen.__context__
    return None


def _send(client: AITBCHTTPClient, method: str, path: str, query_params, request_body, idempotency_key):
    if method == "GET":
        # get_json() accepts either JSON shape: several list endpoints
        # (e.g. blockchain-rpc bridge/pending) return an array, and get()
        # raises TypeError on those via expect_object.
        return client.get_json(path, params=query_params)
    if method == "POST":
        return client.post(path, json=request_body, idempotency_key=idempotency_key)
    if method == "PUT":
        return client.put(path, json=request_body, idempotency_key=idempotency_key)
    if method == "PATCH":
        return client.patch(path, json=request_body, idempotency_key=idempotency_key)
    # else: DELETE — unmatched method names fall through to delete, as before
    return client.delete(path, params=query_params, idempotency_key=idempotency_key)


# Chain escrow settlement routes additionally require the settlement
# node's dedicated credential (X-Settlement-Key, #1917) on top of the
# shared RPC key. ``aitbc http call --auth rpc`` attaches it automatically
# for exactly those paths when the CLI config carries it.
_ESCROW_SETTLEMENT_PATH_RE = re.compile(r"^(?:rpc/)?escrow/[^/]+/(?:release|refund)/?$")


def _resolve_settlement_key() -> str | None:
    """The configured escrow settlement credential, or None.

    Same failure contract as ``_resolve_auth_key``: an unreadable/broken
    config must not block the call — the chain then refuses the settlement
    routes, which is the intended fail-closed behaviour.
    """
    import yaml

    try:
        return get_config().blockchain_rpc_settlement_api_key or None
    except (OSError, ValueError, yaml.YAMLError):
        return None


def _auth_client(
    *,
    base_url: str,
    timeout: int,
    url: str | None,
    api_key: str | None,
    resolved_key: str | None,
    auth_kind: str,
    path: str = "",
):
    """Build the HTTP client with the right credential.

    --url retargets the request at an arbitrary host: a configured or stored
    credential must never ride along — that is silent key exfiltration to
    whatever URL was passed (and the generated MCP tool exposes --url). Only
    an explicit --api-key may authenticate to a custom URL.
    """
    suppress_stored = bool(url) and api_key is None
    if suppress_stored and resolved_key:
        click.echo(
            f"--url is set: the configured credential is not sent to {url}. Pass --api-key explicitly to authenticate.",
            err=True,
        )

    if auth_kind == "trading":
        trading_token = api_key or (None if suppress_stored else resolved_key)
        if not trading_token:
            raise click.ClickException(
                "No trading API key configured: set TRADING_API_KEY or a readable /etc/aitbc/aitbc-trading.env"
            )
        return AITBCHTTPClient(
            base_url=base_url,
            timeout=timeout,
            headers={"X-Trading-Api-Key": trading_token},
        )
    # Service-key kinds name a fleet credential, not the caller's identity:
    # a stored `aitbc auth login` token must not shadow BLOCKCHAIN_RPC_API_KEY
    # / the miner key — the key-gated routes only accept X-API-Key, so the
    # Bearer/API-key store value just produced a 403 (#2271 parity sweep).
    use_store = auth_kind not in {"miner", "rpc", "gpu"}
    kwargs = {} if suppress_stored else auth_client_kwargs(api_key, resolved_key, use_store=use_store)
    headers = dict(kwargs.pop("headers", {}) or {})
    # The settlement credential is stored config like the RPC key: it only
    # rides to the configured service base, never to a --url retarget —
    # an explicit --api-key does not authorize leaking it either.
    if (
        auth_kind == "rpc"
        and not url
        and _ESCROW_SETTLEMENT_PATH_RE.match(path.strip("/"))
        and (settlement_key := _resolve_settlement_key())
    ):
        headers["X-Settlement-Key"] = settlement_key
    if headers:
        kwargs["headers"] = headers
    return AITBCHTTPClient(
        base_url=base_url,
        timeout=timeout,
        **kwargs,
    )


@http.command(
    name="call",
    epilog="""Examples:

  aitbc http call blockchain-rpc height

  aitbc http call blockchain-rpc /health    # leading "/" escapes the /rpc mount to the service root

  aitbc http call market v1/offers --params '{"limit": "5"}'

  aitbc http call wallet v1/wallets --method POST --body '{"wallet_id": "genesis"}'""",
)
@click.argument("service")
@click.argument("path")
@click.option("--method", "-X", default="GET", help="HTTP method (GET, POST, PUT, PATCH, DELETE)")
@click.option("--params", default=None, help="JSON object of query parameters")
@click.option("--body", default=None, help="JSON object request body")
@click.option(
    "--body-stdin",
    "body_stdin",
    is_flag=True,
    default=False,
    help="Read the JSON request body from stdin instead of --body (keeps secrets off the command line)",
)
@click.option("--url", default=None, help="Override the service base URL")
@click.option("--api-key", default=None, help="API key header (X-API-Key; X-Trading-Api-Key with --auth trading)")
@click.option(
    "--auth",
    "auth_kind",
    type=click.Choice(["none", "miner", "rpc", "trading", "gpu"]),
    default="none",
    help="Use configured API key for auth ('miner' = coordinator/miner key, 'rpc' = blockchain RPC key, 'trading' = trading service key, 'gpu' = GPU service key)",
)
@click.option(
    "--auth-env",
    "auth_env",
    default=None,
    help="Env file to source MINER_API_KEYS from when --auth miner (default: /etc/aitbc/aitbc-coordinator-api.env)",
)
@click.option("--timeout", type=int, default=30, help="Request timeout in seconds")
@click.option(
    "--idempotency-key",
    default=None,
    help="Idempotency-Key header for write requests; enables safe retry of ambiguous outcomes",
)
@click.option(
    "--expect-status",
    "expect_status",
    type=int,
    multiple=True,
    help="HTTP status codes to treat as an expected answer (repeatable); prints {'status', 'detail'} and exits 0",
)
@OUTPUT_FORMAT_OPTION
@click.pass_context
def call_http(
    ctx,
    service: str,
    path: str,
    method: str,
    params: str | None,
    body: str | None,
    body_stdin: bool,
    url: str | None,
    api_key: str | None,
    auth_kind: str,
    auth_env: str | None,
    timeout: int,
    idempotency_key: str | None,
    expect_status: tuple[int, ...],
    output_format: str,
):
    """Call an AITBC HTTP endpoint by service name and path."""
    service = _normalize_service_name(service)

    # An absolute URL in PATH would retarget the request while
    # ``suppress_stored`` only watches --url — stored credentials would ride
    # to whatever host the path names (PI-SDK-04). --url is the retarget
    # flag; PATH stays a path.
    if path.startswith(("http://", "https://")):
        raise click.ClickException(
            "PATH must be relative to the service base URL; use --url to retarget the request to another host"
        )

    base_url: str | None
    if url:
        base_url = url
    else:
        base_url = _service_base(service)
        if not base_url:
            raise click.ClickException(f"Unknown service: {service}. Use --url or one of: {', '.join(sorted(_SERVICE_BASES))}")

    # #2217: alias bases may carry a mount prefix (blockchain-rpc is mounted
    # at /rpc so bare RPC paths like `height` resolve under it). A PATH with a
    # leading "/" instead names a path on the service *origin*, letting
    # `aitbc http call blockchain-rpc /health` reach the root /health endpoint
    # instead of the nonexistent /rpc/health. --url bases are used verbatim.
    if not url and path.startswith("/"):
        base_url = origin_base_url(base_url)

    query_params = _json_option(params, "params")
    request_body = _request_body_option(body, body_stdin)
    resolved_key = _resolve_auth_key(api_key, auth_kind, auth_env)

    output_format = resolve_output_format(ctx, output_format)
    method = method.upper()
    if method not in {"GET", "POST", "PUT", "PATCH", "DELETE"}:
        raise click.ClickException(f"Unsupported HTTP method: {method}")

    # --api-key wins; otherwise a stored `aitbc auth login` JWT goes out as
    # Bearer before falling back to the resolved/configured API key. The trading
    # service authenticates on X-Trading-Api-Key, so --auth trading bypasses
    # auth_client_kwargs (which only emits X-API-Key) and fails loudly when no
    # trading key resolves — silently sending an unrelated credential would
    # surface as a misleading "Missing API key" 401.
    client = _auth_client(
        base_url=base_url,
        timeout=timeout,
        url=url,
        api_key=api_key,
        resolved_key=resolved_key,
        auth_kind=auth_kind,
        path=path,
    )
    try:
        result = _send(client, method, path, query_params, request_body, idempotency_key)
        output(result, output_format, title=f"{method} {service}/{path}")
    except (RateLimitError, CircuitBreakerOpenError) as e:
        raise click.ClickException(f"{type(e).__name__} calling {service}/{path}: {e}") from e
    except NetworkError as e:
        status = http_response_status(e)
        if status is not None and status in expect_status:
            output(
                {"status": status, "detail": http_error_detail(e) or _error_response_body(e)},
                output_format,
                title=f"{method} {service}/{path}",
            )
            return
        if status is not None:
            detail = http_error_detail(e) or e
            raise click.ClickException(f"HTTP {status} from {service}/{path}: {detail}") from e
        raise click.ClickException(f"Network error calling {service}/{path}: {e}") from e
    finally:
        client.close()
