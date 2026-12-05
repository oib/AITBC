"""Customer and shop operational dashboards for the AITBC CLI."""

from __future__ import annotations

import ipaddress
import os
import socket
from collections import Counter
from typing import Any, cast
from urllib.parse import urlparse

import click
import httpx

from aitbc.exceptions import AITBCError
from ..auth import AuthManager, ExpiredAdminToken, ExpiredClientToken
from ..config import _resolve_market_api_key, _resolve_wallet_api_key
from ..utils import error, info, output, success, warning
from ..utils.address import to_canonical
from ..utils.error_handling import CLIError, LOGIN_HINT, LOGIN_REJECTED_HINT, is_unauthorized
from ..utils.http_client import AITBCHTTPClient, JSONResponse, NetworkError, get_logger
from aitbc.config.hub import normalize_hub_base
from aitbc.utils import format_ait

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

_MINER_ENV_FILE = "/etc/aitbc/aitbc-miner.env"
_MINER_UNIT_FILE = "/opt/aitbc/apps/miner/aitbc-miner.service"


def _parse_env_assignment(line: str) -> tuple[str, str] | None:
    line = line.strip()
    if not line or line.startswith("#") or "=" not in line:
        return None
    if line.startswith("Environment="):
        line = line.split("=", 1)[1].strip().strip("'\"")
    key, value = line.split("=", 1)
    key, value = key.strip().strip("'\""), value.strip().strip("'\"")
    if key in ("MINER_ID", "MINER_API_KEY", "AITBC_API_KEY", "MINER_WALLET_ADDRESS", "SHOP_WALLET_ADDRESS") and value:
        return key, value
    return None


def _miner_env() -> dict[str, str]:
    """Return miner identity, auth key, and payout-wallet fields from miner env sources."""
    values: dict[str, str] = {}
    for key in ("MINER_ID", "MINER_API_KEY", "AITBC_API_KEY", "MINER_WALLET_ADDRESS", "SHOP_WALLET_ADDRESS"):
        value = os.environ.get(key)
        if value:
            values[key] = value
    for path in (_MINER_ENV_FILE, _MINER_UNIT_FILE):
        try:
            with open(path) as handle:
                for raw in handle:
                    parsed = _parse_env_assignment(raw)
                    if parsed and parsed[0] not in values:
                        values[parsed[0]] = parsed[1]
        except OSError:
            logger.debug("Could not read %s", path, exc_info=True)
    return values


def _ctx_obj(ctx: click.Context | dict[str, Any]) -> dict[str, Any]:
    """Return the CLI object dict from a Click context or a plain dict."""
    obj = getattr(ctx, "obj", ctx)
    return obj if isinstance(obj, dict) else {}


def _auth_headers(ctx: click.Context | dict[str, Any], role: str = "client") -> dict[str, str] | None:
    """Return auth headers for a dashboard role.

    Customer views use a client JWT. Shop views use miner API-key auth
    (``X-Api-Key`` / ``X-Miner-ID``), matching production miners. A client JWT
    must not be sent to miner-only endpoints: AuthMiddleware rejects
    role=client on ``/v1/miners/*`` with 401.
    """
    obj = _ctx_obj(ctx)
    if role == "miner":
        miner_env = _miner_env()
        api_key = obj.get("api_key") or miner_env.get("MINER_API_KEY") or miner_env.get("AITBC_API_KEY")
        if not api_key:
            return None
        headers = {"X-Api-Key": api_key}
        miner_id = miner_env.get("MINER_ID")
        if miner_id:
            headers["X-Miner-ID"] = miner_id
        return headers

    token = obj.get("api_key")
    if not token:
        # get_client_token raises ExpiredClientToken on a stale JWT so the
        # command fails fast with a re-login hint instead of a bare 401 (#2138).
        token = AuthManager().get_client_token(warn_within_seconds=24 * 3600)
    if token:
        return {"Authorization": f"Bearer {token}"}
    return None


def _coord_headers(ctx: click.Context | dict[str, Any]) -> dict[str, str] | None:
    """Coordinator auth for the shop dashboard: miner key, else stored client (#2138).

    ``/v1/monitoring/metrics`` and ``/v1/jobs*`` accept any authenticated role, so a
    stored client JWT is enough for those sections when no miner key exists;
    miner-only routes still refuse it, and ``_safe_get`` degrades them as
    before. A client JWT is never sent *instead of* a miner key — miner auth
    wins whenever it resolves.
    """
    miner = _auth_headers(ctx, role="miner")
    if miner is not None:
        return miner
    # #3949: an expired/absent client login must not abort the whole shop
    # dashboard — get_client_token raises ExpiredClientToken, which is the
    # fail-fast contract for customer-facing commands (#2138) but wrong here:
    # sections degrade individually through _safe_get instead.
    try:
        return _auth_headers(ctx)
    except ExpiredClientToken:
        return None


def _coordinator_base_url(ctx: click.Context) -> str:
    """Return the coordinator base URL without a trailing /v1 path.

    The coordinator routers are mounted under /v1, and callers below use
    absolute /v1/... endpoints. If the configured URL already ends in /v1,
    strip it to avoid doubling the path.
    """
    config = ctx.obj["config"]
    url = ctx.obj.get("url") or config.coordinator_api_url or "http://localhost:8203"
    url = url.rstrip("/")
    if url.endswith("/v1"):
        url = url[:-3]
    return url


def _client(ctx: click.Context, base_url: str | None = None, timeout: int = 10) -> AITBCHTTPClient:
    url = base_url or _coordinator_base_url(ctx)
    headers = _auth_headers(ctx)
    return AITBCHTTPClient(base_url=url, timeout=timeout, headers=headers)


_AUTH_HINT_SHOWN = False

#: Dashboard sections whose fetch failed during the current command run
#: (#2552). Reset by each dashboard command; a section that could not be
#: fetched must surface as unavailable, not as a silent zero/empty render.
_SECTION_FAILURES: set[str] = set()
_SECTION_REFUSED_FAILURES: set[str] = set()


def _reset_section_failures() -> None:
    _SECTION_FAILURES.clear()
    _SECTION_REFUSED_FAILURES.clear()


def _note_section_failure(section: str | None, *, refused: bool = False) -> None:
    if section:
        _SECTION_FAILURES.add(section)
        if refused:
            _SECTION_REFUSED_FAILURES.add(section)


def _connection_refused(exc: BaseException) -> bool:
    """Whether ``exc`` is a TCP connection-refused failure, including wrapped clients."""
    cur: BaseException | None = exc
    for _ in range(8):
        if cur is None:
            break
        if isinstance(cur, ConnectionRefusedError):
            return True
        cur = cur.__cause__ or cur.__context__
    text = str(exc).lower()
    return "connection refused" in text or "errno 111" in text


def _finish_dashboard(
    ctx: click.Context,
    dashboard_data: dict[str, Any],
    output_format: str,
    title: str,
    loaded_message: str | None,
    attempted_sections: set[str],
) -> None:
    """Render the dashboard, then report degraded sections honestly (#2552).

    Any failed section is named in ``summary.unavailable_sections`` and a
    stderr banner. A connection-refused section fails the command even when
    other sections rendered (#3984); otherwise the command exits non-zero when
    every attempted section failed instead of printing "loaded" over an empty
    dashboard.
    """
    failed = sorted(_SECTION_FAILURES)
    if failed:
        dashboard_data.setdefault("summary", {})["unavailable_sections"] = failed
    output(dashboard_data, output_format, title=title)
    if failed:
        warning(f"Dashboard sections unavailable: {', '.join(failed)}")
    refused = sorted(_SECTION_REFUSED_FAILURES)
    if refused:
        error(f"Dashboard sections connection-refused: {', '.join(refused)}")
        raise SystemExit(1)
    if attempted_sections and attempted_sections <= _SECTION_FAILURES:
        error("All dashboard sections failed — nothing could be loaded")
        raise SystemExit(1)
    if not failed and loaded_message:
        success(loaded_message)


def _warn_unauthorized_once(client: AITBCHTTPClient) -> None:
    """Surface the auth-login hint once per dashboard run on a coordinator 401 (#2138).

    ``_safe_get`` degrades failed sections to empty, which hid the fleet's
    stale-JWT 401s behind silent gaps. The hint splits on whether the client
    actually carried a credential: sent-and-rejected vs never-authenticated.
    """
    global _AUTH_HINT_SHOWN
    if _AUTH_HINT_SHOWN:
        return
    _AUTH_HINT_SHOWN = True
    headers = getattr(client, "headers", {}) or {}
    if headers.get("Authorization") or headers.get("X-Api-Key"):
        warning(LOGIN_REJECTED_HINT)
    else:
        warning(LOGIN_HINT)


def _safe_get(
    client: AITBCHTTPClient,
    path: str,
    params: dict[str, Any] | None = None,
    section: str | None = None,
) -> JSONResponse | None:
    # Several dashboard endpoints return a bare array, so this takes the honest union
    # and every caller decides the shape -- see aitbc/network/json_types.py.
    try:
        return client.get_json(path, params=params)
    except NetworkError as e:
        if is_unauthorized(e):
            _warn_unauthorized_once(client)
        logger.warning("Dashboard GET %s failed: %s", path, e)
        _note_section_failure(section, refused=_connection_refused(e))
        return None
    except _OPS_ERRORS as e:
        logger.warning("Dashboard GET %s failed: %s", path, e)
        _note_section_failure(section, refused=_connection_refused(e))
        return None


def _http_status(exc: BaseException) -> int | None:
    """Return the HTTP status code from a NetworkError cause chain, if present."""
    cur: BaseException | None = exc
    for _ in range(5):
        if cur is None:
            return None
        status = getattr(getattr(cur, "response", None), "status_code", None)
        if isinstance(status, int):
            return status
        cur = cur.__cause__ or cur.__context__
    return None


def _with_query(path: str, params: dict[str, Any] | None) -> str:
    """Append ``params`` to ``path`` as a query string (client.post takes no params arg)."""
    if not params:
        return path
    from urllib.parse import urlencode

    sep = "&" if "?" in path else "?"
    return f"{path}{sep}{urlencode(params)}"


def _safe_post_or_get(
    client: AITBCHTTPClient,
    path: str,
    params: dict[str, Any] | None = None,
    section: str | None = None,
) -> JSONResponse | None:
    """POST ``path``, retrying as GET when the peer only allows GET (405).

    The coordinator-api registers the miner job/earnings reads as POST, but a
    dashboard can point at a deployment or proxy where they are GET-only; on a
    405 we retry as GET with the same params in the query string.
    """
    try:
        return client.post(_with_query(path, params))
    except NetworkError as e:
        if is_unauthorized(e):
            _warn_unauthorized_once(client)
        if _http_status(e) != 405:
            logger.warning("Dashboard POST %s failed: %s", path, e)
            _note_section_failure(section, refused=_connection_refused(e))
            return None
        logger.debug("POST %s not allowed; retrying as GET", path)
    except _OPS_ERRORS as e:
        logger.warning("Dashboard POST %s failed: %s", path, e)
        _note_section_failure(section, refused=_connection_refused(e))
        return None
    return _safe_get(client, path, params=params, section=section)


def _blockchain_balance(rpc_url: str, address: str, chain_id: str) -> tuple[int | None, int, str]:
    """Return on-chain balance, nonce and chain_id for an address (any accepted spelling).

    #2551: balance is None when the RPC lookup fails — a fabricated 0 read as
    a real '0 AIT' balance when the wallet daemon was down too.
    """
    try:
        canon = to_canonical(address)
        client = AITBCHTTPClient(base_url=rpc_url, timeout=10)
        data = client.get(f"/rpc/account/{canon}") or {}
        return int(data.get("balance", 0)), int(data.get("nonce", 0)), data.get("chain_id", chain_id)
    except _OPS_ERRORS:
        logger.debug("Blockchain balance query failed for %s", address, exc_info=True)
        return None, 0, chain_id


def _live_wallet_balance(
    wallet_client: AITBCHTTPClient,
    wallet_id: str,
    address: str,
    chain_id: str,
    blockchain_rpc_url: str,
) -> dict[str, Any]:
    """Return wallet balance, preferring the daemon and falling back to the blockchain RPC."""
    balance: Any = "N/A"
    fallback = False
    try:
        # The wallet daemon's balance route is /v1/wallets/{id}/balance; the
        # /v1/chains/{chain}/wallets/... tree is commented out in api_rest.py.
        balance_data = wallet_client.get(f"/v1/wallets/{wallet_id}/balance") or {}
        balance = balance_data.get("balance", "N/A")
    # wallet-daemon probe falls back to the blockchain RPC
    except Exception as e:  # noqa: BLE001
        logger.debug("wallet balance probe failed for %s: %s", wallet_id, type(e).__name__)
        fallback = True
    if balance in (None, "N/A", ""):
        fallback = True
    if fallback:
        rpc_balance, _, _ = _blockchain_balance(blockchain_rpc_url, address, chain_id)
        # #2551: both sources down -> 'N/A', not a fabricated zero.
        balance = rpc_balance if rpc_balance is not None else "N/A"
    balance_ait = format_ait(balance) if not isinstance(balance, str) or balance not in ("N/A", "") else "N/A"
    return {"balance": balance, "balance_ait": balance_ait}


def _escrow_payment_status(blockchain_rpc_url: str, job_id: str) -> str | None:
    """Query on-chain escrow state and map it to a payment_status string."""
    try:
        from ...config import get_config

        config = get_config()
        api_key = getattr(config, "blockchain_rpc_api_key", None)
        client = AITBCHTTPClient(base_url=blockchain_rpc_url, timeout=10, api_key=api_key)
        data = client.get(f"/rpc/escrow/{job_id}") or {}
        state = (data.get("state") or data.get("status") or "").lower()
        mapping = {
            "created": "escrowed",
            "funded": "escrowed",
            "locked": "escrowed",
            "job_started": "escrowed",
            "job_completed": "escrowed",
            "released": "released",
            "refunded": "refunded",
        }
        return mapping.get(state)
    except _OPS_ERRORS:
        logger.debug("Escrow payment status query failed for %s", job_id, exc_info=True)
        return None


def _enrich_jobs_with_escrow(jobs: list[Any], blockchain_rpc_url: str) -> None:
    """Override coordinator payment_status with on-chain escrow state when available."""
    for job in jobs:
        if not isinstance(job, dict):
            continue
        job_id = job.get("job_id") or job.get("id")
        if not job_id:
            continue
        ps = _escrow_payment_status(blockchain_rpc_url, job_id)
        if ps:
            job["payment_status"] = ps


def _model_for_job(job: dict[str, Any]) -> str:
    """Extract the model name from a job record."""
    payload = job.get("payload") or {}
    result = job.get("result") or {}
    return (
        result.get("model")
        or payload.get("model")
        or (result.get("result") or {}).get("model")
        or (result.get("receipt") or {}).get("model")
        or "N/A"
    )


@click.group(
    epilog="""Examples:

  aitbc dashboard customer

  aitbc dashboard shop"""
)
def dashboard():
    """Display operational dashboards for customers and shop operators."""
    pass


def _job_row(job: dict[str, Any]) -> dict[str, str]:
    requested_at = job.get("requested_at") or job.get("created_at")
    created = str(requested_at)[:19] if requested_at else "N/A"
    return {
        "Job ID": job.get("job_id", job.get("id", "N/A")),
        "State": job.get("state", "N/A"),
        "Payment": job.get("payment_status", "N/A"),
        "Model": _model_for_job(job),
        "Created": created,
    }


def _customer_job_rows(jobs: list[Any]) -> tuple[Counter, Counter, list[dict[str, Any]]]:
    state_counts: Counter = Counter()
    payment_counts: Counter = Counter()
    recent_jobs: list[dict[str, Any]] = []
    for job in jobs:
        if not isinstance(job, dict):
            continue
        state_counts[job.get("state", "UNKNOWN")] += 1
        payment_counts[job.get("payment_status", "unknown")] += 1
        recent_jobs.append(_job_row(job))
    return state_counts, payment_counts, recent_jobs


def _wallet_balance_rows(
    ctx: click.Context,
    config,
    blockchain_rpc_url: str,
    wallet_limit: int,
) -> list[dict[str, Any]]:
    """Wallet balances from the wallet daemon; empty when it is unreachable."""
    wallet_balances: list[dict[str, Any]] = []
    try:
        wallet_client = AITBCHTTPClient(
            base_url=config.wallet_daemon_url,
            timeout=10,
            api_key=_resolve_wallet_api_key(config),
        )
        wallets_data = wallet_client.get_json("/v1/wallets") or {}
        wallets = wallets_data.get("items", []) if isinstance(wallets_data, dict) else []
        chain_id = ctx.obj.get("chain_id") or "ait-devnet"
        for wallet in wallets[:wallet_limit]:
            if not isinstance(wallet, dict):
                continue
            wallet_id = wallet.get("wallet_id", "N/A")
            address = wallet.get("address") or wallet.get("metadata", {}).get("address", "N/A")
            canonical = to_canonical(address)
            bal_info = _live_wallet_balance(wallet_client, wallet_id, address, chain_id, blockchain_rpc_url)
            wallet_balances.append(
                {
                    "Wallet": wallet_id,
                    "Address": address,
                    "Canonical": canonical,
                    "Balance AIT": bal_info["balance_ait"],
                }
            )
    except NetworkError as e:
        logger.warning("Wallet daemon unavailable: %s", e)
        _note_section_failure("wallets")
    return wallet_balances


def _resolve_miner_id(miner_id: str | None, config) -> str:
    if miner_id:
        return miner_id
    return (
        _miner_env().get("MINER_ID")
        or os.environ.get("NODE_ID")
        or socket.gethostname()
        or getattr(config, "node_id", "")
        or "unknown"
    )


def _shop_coord_client(ctx: click.Context, miner_id: str) -> tuple[AITBCHTTPClient, dict[str, str] | None]:
    # Miner-role headers for /v1/miners/* and /v1/monitoring/metrics (ANY
    # authenticated role; the /dashboard* internals are ADMIN since #3021).
    miner_headers = _coord_headers(ctx)
    if miner_headers is not None:
        # The path miner_id comes from --miner-id/NODE_ID/hostname while
        # _auth_headers only reads MINER_ID; the coordinator refuses a
        # path/header mismatch (#804), so pin the header to the resolved id.
        miner_headers = {**miner_headers, "X-Miner-ID": miner_id}
    coord_url = _coordinator_base_url(ctx)
    return AITBCHTTPClient(base_url=coord_url, timeout=15, headers=miner_headers), miner_headers


def _shop_miner_activity(
    coord_client: AITBCHTTPClient,
    miner_headers: dict[str, str] | None,
    miner_id: str,
    limit: int,
    blockchain_rpc_url: str,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Jobs and earnings for this miner; empty unless a miner API key is in play."""
    # /v1/miners/* is MINER-level: a Bearer JWT (client/admin role) would only 403, so
    # skip those calls unless a miner API key (X-Api-Key) is in play —
    # the dashboard degrades to the shop-scoped endpoint set (#2140).
    has_miner_auth = bool(miner_headers and miner_headers.get("X-Api-Key"))
    miner_jobs: list[dict[str, Any]] = []
    miner_earnings: dict[str, Any] = {}
    if miner_id and has_miner_auth:
        jobs_resp = _safe_post_or_get(coord_client, f"/v1/miners/{miner_id}/jobs", {"limit": limit}, section="miner_activity")
        if isinstance(jobs_resp, list):
            miner_jobs = jobs_resp
        elif jobs_resp:
            miner_jobs = cast(list[dict[str, Any]], jobs_resp.get("jobs", jobs_resp.get("items", [])))
        earnings_resp = _safe_post_or_get(coord_client, f"/v1/miners/{miner_id}/earnings", section="miner_activity")
        if earnings_resp:
            miner_earnings = earnings_resp if isinstance(earnings_resp, dict) else {}

    _enrich_jobs_with_escrow(miner_jobs, blockchain_rpc_url)
    return miner_jobs, miner_earnings


def _url_hostname(url: str) -> str:
    raw = str(url or "").strip()
    if not raw:
        return ""
    return (urlparse(raw if "://" in raw else f"//{raw}").hostname or "").lower()


def _is_loopback_url(url: str) -> bool:
    host = _url_hostname(url)
    if host in {"", "localhost"}:
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _config_str(config, name: str) -> str:
    value = getattr(config, name, "")
    return value.strip() if isinstance(value, str) else ""


def _edge_api_base_url(config) -> str:
    edge_host = _config_str(config, "edge_api_host")
    if not edge_host:
        return ""
    if edge_host.startswith(("http://", "https://")):
        return edge_host.rstrip("/")
    edge_port = getattr(config, "edge_api_port", 8111)
    if not isinstance(edge_port, int):
        edge_port = 8111
    return f"http://{edge_host}:{edge_port}"


def _configured_shop_base_url(config) -> str:
    """Remote shop node base URL for customer-side shop dashboard reads (#3984)."""
    for candidate in (
        _config_str(config, "shop_url").rstrip("/"),
        _edge_api_base_url(config),
    ):
        if candidate and "://" not in candidate:
            candidate = f"http://{candidate}"
        if candidate.endswith("/v1"):
            candidate = candidate[:-3].rstrip("/")
        if candidate and not _is_loopback_url(candidate):
            return candidate
    return ""


def _shop_edge_auth_headers(ctx: click.Context) -> dict[str, str] | None:
    token = _ctx_obj(ctx).get("api_key")
    if not token:
        try:
            token = AuthManager().get_admin_token()
        except ExpiredAdminToken:
            return None
    return {"Authorization": f"Bearer {token}"} if token else None


def _remote_shop_gpus(ctx: click.Context, shop_url: str) -> list[dict[str, Any]]:
    edge_client = AITBCHTTPClient(base_url=shop_url, timeout=10, headers=_shop_edge_auth_headers(ctx))
    inventory = _safe_get(edge_client, "/v1/gpu/", section="gpus")
    if isinstance(inventory, dict):
        rows = inventory.get("gpus", [])
        if isinstance(rows, list):
            return [g for g in rows if isinstance(g, dict)]
    return []


def _shop_gpus(ctx: click.Context, config, miner_id: str) -> list[dict[str, Any]]:
    """GPUs for this shop: local service inventory, or the configured shop edge remotely."""
    gpu_url = _config_str(config, "gpu_service_url") or "http://localhost:8101"
    shop_url = _configured_shop_base_url(config)
    if shop_url and _is_loopback_url(gpu_url):
        return _remote_shop_gpus(ctx, shop_url)

    gpus: list[dict[str, Any]] = []
    gpu_client = AITBCHTTPClient(
        base_url=gpu_url,
        timeout=10,
        api_key=getattr(config, "gpu_api_key", None),
    )
    if miner_id:
        registered = _safe_get(gpu_client, f"/v1/miners/{miner_id}/gpus", section="gpus")
        if isinstance(registered, list):
            gpus.extend(g for g in registered if isinstance(g, dict))
    # /v1/gpu/discover returns the nvidia-smi spec of the first local GPU as a
    # flat dict ({} when none), not a {"gpus": [...]} wrapper.
    discovered = _safe_get(gpu_client, "/v1/gpu/discover", section="gpus") or {}
    if isinstance(discovered, dict) and discovered.get("model"):
        known = {(g.get("model"), g.get("memory_gb")) for g in gpus}
        if (discovered.get("model"), discovered.get("memory_gb")) not in known:
            gpus.append(discovered)
    return gpus


def _shop_market_offers(ctx: click.Context, config, miner_id: str, limit: int) -> list[dict[str, Any]]:
    """Market offers published by this shop; empty when the market is down."""
    offer_rows: list[dict[str, Any]] = []
    try:
        hub = config.hub_discovery_url or "hub.aitbc.invalid"
        market_client = AITBCHTTPClient(
            base_url=normalize_hub_base(hub) or hub,
            timeout=10,
            # #3949: GET /v1/market/offer is a public read — resolving a client
            # JWT here only crashed the entire dashboard with ExpiredClientToken
            # on shop nodes that carry no client login. The market key rides
            # along best-effort in case the route is ever gated; None is fine.
            api_key=_resolve_market_api_key(config),
        )
        shop_id = miner_id or config.node_id or ""
        miner_env = _miner_env()
        miner_wallet = miner_env.get("SHOP_WALLET_ADDRESS") or miner_env.get("MINER_WALLET_ADDRESS") or ""
        provider_key = to_canonical(miner_wallet) if miner_wallet else shop_id
        offers_data = (
            _safe_get(
                market_client,
                "/v1/market/offer",
                {"limit": limit, "provider": provider_key} if provider_key else {"limit": limit},
                section="market_offers",
            )
            or {}
        )
        offers = offers_data.get("offers", []) if isinstance(offers_data, dict) else []
        if provider_key:
            # Keep the client-side filter too: coordinators/market builds that
            # predate the provider param ignore it and return the full page.
            provider_key_l = provider_key.lower()
            offers = [
                o
                for o in offers
                if str(o.get("node_id", "")) == provider_key or provider_key_l in str(o.get("provider_address", "")).lower()
            ]
        offers = offers[:limit]
        for offer in offers:
            offer_rows.append(
                {
                    "Plugin ID": offer.get("plugin_id", "N/A"),
                    "Model": offer.get("model", "N/A"),
                    "Price": f"{offer.get('price', 0)} {offer.get('price_unit', 'units')}",
                    "Status": offer.get("status", "unknown"),
                    "Rating": f"{offer.get('avg_rating', 0):.1f} ({offer.get('rating_count', 0)})",
                }
            )
    except NetworkError as e:
        logger.warning("Market service unavailable: %s", e)
        _note_section_failure("market_offers")
    return offer_rows


def _shop_sla_violations(sla_client: AITBCHTTPClient, sla_data: dict[str, Any], miner_id: str) -> None:
    sla_violations = _safe_get(sla_client, "/v1/sla/violations", {"miner_id": miner_id, "resolved": "false"})
    if isinstance(sla_violations, list):
        sla_data["open_violations_for_miner"] = len(sla_violations)
    sla_metrics = _safe_get(sla_client, f"/v1/sla/metrics/{miner_id}", {"hours": 24})
    if isinstance(sla_metrics, list):
        latest: dict[str, Any] = {}
        for m in sla_metrics:
            if isinstance(m, dict) and m.get("metric_type") not in latest:
                latest[m["metric_type"]] = m.get("metric_value")
        sla_data["latest_metrics_24h"] = latest


def _shop_sla_data(miner_id: str) -> dict[str, Any]:
    """SLA standing from pool-hub; {'status': 'unavailable'} on any failure."""
    sla_data: dict[str, Any] = {"status": "unavailable"}
    try:
        from .pool_hub import DEFAULT_POOL_HUB_URL, _default_pool_hub_url

        pool_hub_urls = [_default_pool_hub_url()]
        if DEFAULT_POOL_HUB_URL not in pool_hub_urls:
            pool_hub_urls.append(DEFAULT_POOL_HUB_URL)
        for pool_hub_url in pool_hub_urls:
            sla_client = AITBCHTTPClient(base_url=pool_hub_url, timeout=10)
            # /sla/violations and /sla/metrics return lists, /sla/status an object.
            sla_status = _safe_get(sla_client, "/v1/sla/status")
            if not isinstance(sla_status, dict):
                continue
            sla_data = dict(sla_status)
            if miner_id:
                _shop_sla_violations(sla_client, sla_data, miner_id)
            sla_data["pool_hub_url"] = pool_hub_url
            break
    except _OPS_ERRORS as e:
        logger.warning("SLA section unavailable: %s", e)
    if sla_data.get("status") == "unavailable":
        _note_section_failure("sla")
    return sla_data


def _assigned_job_row(job: dict[str, Any]) -> dict[str, str]:
    return {
        "Job ID": job.get("job_id", job.get("id", "N/A")),
        "State": job.get("state", "N/A"),
        "Payment": job.get("payment_status", "N/A"),
        "Model": (
            (job.get("result") or {}).get("model")
            or (job.get("payload") or {}).get("model")
            or ((job.get("result") or {}).get("result") or {}).get("model")
            or "N/A"
        ),
        "Created": str(job.get("requested_at") or job.get("created_at"))[:19],
    }


def _gpu_row(g: dict[str, Any]) -> dict[str, Any]:
    return {
        "Model": g.get("model") or g.get("name") or "N/A",
        "Memory GB": g.get("memory_gb", "N/A"),
        "Status": g.get("status") or "detected",
    }


def _monitoring_sections(metrics: Any) -> tuple[dict[str, Any], dict[str, Any]]:
    if not isinstance(metrics, dict):
        return {}, {}
    return metrics.get("jobs", {}), metrics.get("miners", {})


def _shop_dashboard_data(
    miner_id: str,
    jobs_metrics: dict[str, Any],
    miners_metrics: dict[str, Any],
    miner_jobs: list[dict[str, Any]],
    gpus: list[dict[str, Any]],
    offer_rows: list[dict[str, Any]],
    sla_data: dict[str, Any],
    wallet_balances: list[dict[str, Any]],
    miner_earnings: dict[str, Any],
) -> dict[str, Any]:
    return {
        "summary": {
            "miner_id": miner_id,
            "network_jobs_total": jobs_metrics.get("total", 0),
            "network_jobs_completed": jobs_metrics.get("completed", 0),
            "network_jobs_pending": jobs_metrics.get("pending", 0),
            "network_jobs_failed": jobs_metrics.get("failed", 0),
            "miners_total": miners_metrics.get("total", 0),
            "miners_online": miners_metrics.get("online", 0),
            "gpus_found": len(gpus),
            "offers_published": len(offer_rows),
            "shop_assigned_jobs": len(miner_jobs),
            "wallets": len(wallet_balances),
        },
        "assigned_jobs": [_assigned_job_row(job) for job in (miner_jobs if isinstance(miner_jobs, list) else [])],
        "gpus": [_gpu_row(g) for g in gpus],
        "market_offers": offer_rows,
        "sla": sla_data,
        "wallets": wallet_balances,
        "earnings": {
            "total": miner_earnings.get("total_earnings", "N/A"),
            "paid": miner_earnings.get("paid_earnings", "N/A"),
            "pending": miner_earnings.get("pending_earnings", "N/A"),
        },
    }


@dashboard.command(
    epilog="""Examples:

  aitbc dashboard customer

  aitbc dashboard customer --limit 10 --wallet-limit 5"""
)
@click.option("--limit", type=int, default=20, help="Number of recent jobs to show")
@click.option("--wallet-limit", type=int, default=10, help="Number of wallet balances to show")
@click.pass_context
def customer(ctx: click.Context, limit: int, wallet_limit: int) -> None:
    """Show the customer dashboard with jobs, payments, and wallet balances."""
    _reset_section_failures()
    try:
        config = ctx.obj["config"]
        blockchain_rpc_url = config.blockchain_rpc_url or "http://localhost:8202"
        coord_client = _client(ctx, timeout=15)

        jobs_data = _safe_get(coord_client, "/v1/jobs", {"limit": limit}, section="jobs")
        if isinstance(jobs_data, list):
            jobs = jobs_data
        elif isinstance(jobs_data, dict):
            jobs = jobs_data.get("items", [])
        else:
            jobs = []

        _enrich_jobs_with_escrow(jobs, blockchain_rpc_url)
        state_counts, payment_counts, recent_jobs = _customer_job_rows(jobs)
        wallet_balances = _wallet_balance_rows(ctx, config, blockchain_rpc_url, wallet_limit)

        dashboard_data: dict[str, Any] = {
            "summary": {
                "total_jobs": len(jobs),
                "job_states": dict(state_counts),
                "payment_statuses": dict(payment_counts),
                "wallets": len(wallet_balances),
            },
            "recent_jobs": recent_jobs,
            "wallets": wallet_balances,
        }

        if not jobs and not wallet_balances and not _SECTION_FAILURES:
            info("No jobs or wallets found. Submit a job or create a wallet to populate the dashboard.")
        _finish_dashboard(
            ctx,
            dashboard_data,
            ctx.obj.get("output_format", "table"),
            "Customer Dashboard",
            None if not jobs and not wallet_balances else "Customer dashboard loaded",
            {"jobs", "wallets"},
        )
    except click.Abort:
        raise
    except _OPS_ERRORS as e:
        error(f"Error loading customer dashboard: {e}")
        raise click.Abort() from e


@dashboard.command(
    epilog="""Examples:

  aitbc dashboard shop

  aitbc dashboard shop --miner-id shop-1 --limit 20"""
)
@click.option("--miner-id", help="Miner ID for this shop (optional; defaults to island id)")
@click.option("--limit", type=int, default=20, help="Number of market offers to show")
@click.pass_context
def shop(ctx: click.Context, miner_id: str | None, limit: int) -> None:
    """Show the shop dashboard with GPUs, offers, jobs, and earnings."""
    _reset_section_failures()
    try:
        config = ctx.obj["config"]
        blockchain_rpc_url = config.blockchain_rpc_url or "http://localhost:8202"
        miner_id = _resolve_miner_id(miner_id, config)

        coord_client, miner_headers = _shop_coord_client(ctx, miner_id)
        metrics = _safe_get(coord_client, "/v1/monitoring/metrics", section="monitoring") or {}
        jobs_metrics, miners_metrics = _monitoring_sections(metrics)

        miner_jobs, miner_earnings = _shop_miner_activity(coord_client, miner_headers, miner_id, limit, blockchain_rpc_url)
        gpus = _shop_gpus(ctx, config, miner_id)
        offer_rows = _shop_market_offers(ctx, config, miner_id, limit)
        sla_data = _shop_sla_data(miner_id)
        wallet_balances = _wallet_balance_rows(ctx, config, blockchain_rpc_url, 5)

        dashboard_data = _shop_dashboard_data(
            miner_id=miner_id,
            jobs_metrics=jobs_metrics,
            miners_metrics=miners_metrics,
            miner_jobs=miner_jobs,
            gpus=gpus,
            offer_rows=offer_rows,
            sla_data=sla_data,
            wallet_balances=wallet_balances,
            miner_earnings=miner_earnings,
        )

        has_miner_auth = bool(miner_headers and miner_headers.get("X-Api-Key"))
        attempted = {"monitoring", "gpus", "market_offers", "sla", "wallets"}
        if has_miner_auth:
            attempted.add("miner_activity")
        _finish_dashboard(
            ctx,
            dashboard_data,
            ctx.obj.get("output_format", "table"),
            "Shop Dashboard",
            "Shop dashboard loaded",
            attempted,
        )
    except click.Abort:
        raise
    except _OPS_ERRORS as e:
        error(f"Error loading shop dashboard: {e}")
        raise click.Abort() from e
