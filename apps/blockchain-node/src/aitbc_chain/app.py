from __future__ import annotations

import asyncio
import json
import os
import re
import time
import warnings
from collections.abc import AsyncIterator, Callable, MutableMapping
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from anyio import to_thread
from aitbc.network.httpcore_tls_cancel_patch import apply as _apply_tls_cancel_patch

# httpcore#1128: external task cancellation during a TLS handshake leaks
# the socket without this workaround — the chain node has cancellable
# handlers/tasks that probe peers over https (#4526). Must run before the
# first httpx dial in the process.
_apply_tls_cancel_patch()
from fastapi import APIRouter, FastAPI, HTTPException, Request, Response
from aitbc.middleware import (
    LegacyPathRewriteMiddleware,
    RequestValidationMiddleware,
    register_request_validation_error_handler,
    setup_cors,
)
from aitbc.rate_limiting import client_ip_for_rate_limit
from aitbc.security import RateLimiter
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import JSONResponse, PlainTextResponse
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest
from starlette.types import Message, Receive, Scope, Send

from .chain_id import ChainIdNotConfigured, resolve_chain_id
from .database import ChainDbMissingError, ForeignChainDbError
from .config import settings
from .consensus_digest import consensus_config_digest
from .database import init_db, session_scope
from .gossip import create_backend, gossip_broker
from .lease_tracker import lease_tracker
from .logger import get_logger
from .mempool import init_mempool, mempool_store_identity
from .metrics import metrics_registry

# registers counters on the default registry
from . import chain_isolation_metrics as _chain_isolation_metrics  # noqa: F401
from .network.island_manager import create_island_manager
from .rpc.escrow_routes import get_node_wallet_address
from .rpc.escrow_routes import router as escrow_router
from .rpc.router import router as rpc_router
from .rpc.utils import get_supported_chains, set_poa_proposer
from .rpc.websocket import router as websocket_router
from .rpc.websocket import shutdown_chain_brokers

from aitbc.aitbc_logging import configure_logging
from aitbc.async_tasks import create_task_with_logging

market_router: APIRouter | None
try:
    from .rpc.market import router as market_router
except ImportError:
    market_router = None
_app_logger = get_logger("aitbc_chain.app")

_RPC_LOG_SERVICE_NAME_ENV = "AITBC_RPC_LOG_SERVICE_NAME"
_RPC_LOG_SERVICE_NAME_DEFAULT = "blockchain-rpc"
_RPC_LOG_SERVICE_NAME_RE = re.compile(r"[a-z0-9][a-z0-9-]{0,62}")


def _rpc_log_service_name() -> str:
    configured = os.getenv(_RPC_LOG_SERVICE_NAME_ENV, _RPC_LOG_SERVICE_NAME_DEFAULT).strip()
    if _RPC_LOG_SERVICE_NAME_RE.fullmatch(configured):
        return configured
    warnings.warn(
        f"invalid {_RPC_LOG_SERVICE_NAME_ENV}={configured!r}; using {_RPC_LOG_SERVICE_NAME_DEFAULT!r}",
        RuntimeWarning,
        stacklevel=2,
    )
    return _RPC_LOG_SERVICE_NAME_DEFAULT


def _effective_block_production_enabled() -> bool:
    """Whether block production is on for this node, env override applied.

    The override exists so a follower can be pressed into producing during
    failover; /ready evaluates the same effective value as startup so a node
    that was told to produce but cannot sign is reported unready rather than
    silently unhealthy.
    """
    enabled = settings.enable_block_production
    override = _env_value("AITBC_FORCE_ENABLE_BLOCK_PRODUCTION", "ENABLE_BLOCK_PRODUCTION", "enable_block_production")
    if override is not None:
        enabled = override.strip().lower() in {"1", "true", "yes", "on"}
    return enabled


def _env_value(*names: str) -> str | None:
    for name in names:
        value = os.getenv(name)
        if value is not None:
            return value
    return None


def _sanitize_url(url: str) -> str:
    """Remove credentials from a URL before logging."""
    from urllib.parse import urlparse, urlunparse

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


class WildcardWriteCORSGate:
    """Deny cross-origin writes when CORS would answer with a wildcard origin.

    ``CORSMiddleware`` emits ``Access-Control-Allow-Origin: *`` for every
    origin when the deployment sets ``CORS_ORIGINS=*`` (the live Hub does).
    Reads under that policy are fine — the amplification risk is a hostile
    site driving visitors' browsers to POST mutations (/rpc/join key
    mints, /rpc/transaction) and read the responses. Browsers gate both on
    CORS: preflight for non-simple requests, and response readability for
    everything else, so stripping the wildcard ACAO on unsafe methods and
    on preflights that ask for an unsafe method closes the write path
    while leaving reads untouched.

    Only the literal ``*`` value is removed — an explicit origin
    allowlist configured via ``CORS_ORIGINS`` is unaffected, so the gate
    is safe to install unconditionally. Pure ASGI like the other
    middleware here: no anyio task or contextvar copy per request.
    """

    _SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})

    def __init__(self, app: Any) -> None:
        self.app = app

    @staticmethod
    def _is_unsafe(scope: Scope) -> bool:
        method = scope.get("method", "").upper()
        if method in ("GET", "HEAD"):
            return False
        if method == "OPTIONS":
            # Preflight: unsafe only when the requested method is unsafe.
            headers = dict(scope.get("headers") or [])
            requested = headers.get(b"access-control-request-method", b"").decode("latin-1").upper()
            return requested not in ("", "GET", "HEAD", "OPTIONS")
        return True

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or not self._is_unsafe(scope):
            await self.app(scope, receive, send)
            return

        async def send_without_wildcard_acao(message: MutableMapping[str, Any]) -> None:
            if message["type"] == "http.response.start":
                headers = message.get("headers") or []
                message["headers"] = [
                    (k, v) for k, v in headers if not (k.lower() == b"access-control-allow-origin" and v.strip() == b"*")
                ]
            await send(message)

        await self.app(scope, receive, send_without_wildcard_acao)


class RateLimitMiddleware:
    """Rate limit requests by client IP.

    Pure ASGI rather than ``BaseHTTPMiddleware``: the base class spawns an
    anyio task and copies contextvars on every request.

    **Per-worker semantics (Refs #745):** the counter lives in process
    memory, so under ``--workers N`` each worker enforces
    ``max_requests`` independently — the fleet-effective ceiling is
    N × ``max_requests`` and a client can hit 429 on one retry and 200
    on the next depending on which worker serves it. Size
    ``max_requests`` for the per-worker share, not the total.

    The bookkeeping is delegated to the shared
    ``aitbc.security.RateLimiter``: it sweeps stale keys once per window
    and caps the table at ``_MAX_TRACKED_KEYS``, so one-shot internet
    scan traffic cannot grow the per-IP dict monotonically (#3823,
    MEM-RPC-RATELIMIT-KEYS-1). The old inline dict trimmed timestamps
    inside each list but never deleted the key itself.
    """

    def __init__(self, app: Any, max_requests: int = 1000, window_seconds: int = 60) -> None:
        self.app = app
        self._max_requests = max_requests
        self._window = window_seconds
        self._limiter = RateLimiter(rate=max_requests, per=window_seconds)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        request = Request(scope)
        client_ip = request.client.host if request.client else "unknown"
        if not self._limiter.is_allowed(client_ip):
            metrics_registry.increment("rpc_rate_limited_total")
            response = JSONResponse(
                status_code=429, content={"detail": "Rate limit exceeded"}, headers={"Retry-After": str(self._window)}
            )
            await response(scope, receive, send)
            return
        await self.app(scope, receive, send)


# A GET 404 on the account routes is the ordinary "no account row" answer —
# the authority-balance scraper polls a deliberately-absent account every
# minute — so it logs below WARNING. A GET 404 for a well-formed transaction
# hash is the same shape: "not sealed yet" is what a pending-tx poller sees.
# Only a full 0x+64-hex hash qualifies — non-hash ids still warn, as does
# every other client error. A GET 404 on /rpc/escrow/{key} is the same
# expected miss: escrow keys are arbitrary job ids and "no escrow row" is
# the normal answer for the market sweeper's adoption probe (#2430).
_ACCOUNT_MISS_PATH = re.compile(r"/rpc/accounts?/[^/]+/?$")
_TX_MISS_PATH = re.compile(r"/rpc/transaction/0x[0-9a-fA-F]{64}/?$")
_ESCROW_MISS_PATH = re.compile(r"/rpc/escrow/[^/]+/?$")


def _expected_get_404(method: str, status_code: int, path: str) -> bool:
    if method != "GET" or status_code != 404:
        return False
    return bool(_ACCOUNT_MISS_PATH.fullmatch(path) or _TX_MISS_PATH.fullmatch(path) or _ESCROW_MISS_PATH.fullmatch(path))


# #1710: paths that must stay reachable while a chain.db is quarantined —
# liveness/readiness/metrics so monitors see the state, plus docs.
_QUARANTINE_EXEMPT_PREFIXES = ("/health", "/ready", "/metrics", "/docs", "/openapi.json", "/redoc")


def _quarantined_chain_ids() -> list[str]:
    """Served chains whose chain.db is quarantined (#1740/#1772 marker-aware)."""
    from .database import is_chain_db_quarantined

    return [cid for cid in get_supported_chains() if is_chain_db_quarantined(cid)]


def _quarantine_exempt(path: str) -> bool:
    return any(path == p or path.startswith(p + "/") for p in _QUARANTINE_EXEMPT_PREFIXES)


def _not_ready_response(failed: list[str]) -> JSONResponse:
    """503 body for /ready; names quarantined chains so a probe can tell
    "chain db quarantined" from a generic dependency failure (#1710)."""
    content: dict[str, Any] = {
        "status": "not_ready",
        "service": "blockchain-node",
        "error": "readiness check failed",
        "failed": failed,
    }
    quarantined = _quarantined_chain_ids()
    if quarantined:
        content["quarantined_chains"] = quarantined
    return JSONResponse(status_code=503, content=content)


def _chain_quarantine_refusal(
    method: str, path: str, path_with_qs: str, client_host: str, user_agent: str
) -> JSONResponse | None:
    """#1710: structured 503 while any served chain.db is quarantined.

    Reads can keep returning stale 200s (disk-full writes fail while SELECTs
    still work) and writes fail anyway — refuse chain-state endpoints rather
    than answer bare 500s or silent stale data. Liveness/readiness/metrics
    stay reachable so monitors observe the state.
    """
    if _quarantine_exempt(path):
        return None
    quarantined = _quarantined_chain_ids()
    if not quarantined:
        return None
    metrics_registry.increment("rpc_requests_total")
    metrics_registry.increment("rpc_client_errors_total")
    _app_logger.warning(
        "Refusing %s %s from %s (UA: %s): chain db quarantined: %s",
        method,
        path_with_qs,
        client_host,
        user_agent,
        ",".join(quarantined),
    )
    return JSONResponse(
        status_code=503,
        content={
            "status": "quarantined",
            "reason": "chain_db_quarantined",
            "chain_id": quarantined[0],
            "detail": "chain database is quarantined; requests resume when the store recovers",
        },
    )


class RequestLoggingMiddleware:
    """Log all requests with timing and error details.

    Pure ASGI rather than ``BaseHTTPMiddleware``: the base class spawns an
    anyio task and copies contextvars on every request. Status codes are read
    off the ``http.response.start`` message via a send wrapper; a downstream
    exception that escapes before the response starts still gets the same
    503 answer ``call_next`` used to produce.
    """

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        request = Request(scope)
        start = time.perf_counter()
        method = request.method
        path = request.url.path
        query = request.url.query
        path_with_qs = f"{path}?{query}" if query else path
        # Same trusted-proxy derivation as the rate limits: the left-most
        # X-Forwarded-For entry is client-written and let a caller put any
        # address into this log (#1244).
        client_host = client_ip_for_rate_limit(request)
        user_agent = request.headers.get("user-agent", "unknown")
        # An explicit chain_id outside supported_chains can only fail later —
        # unguarded routes resolve it into session_scope, where get_engine
        # opens a stray data/<chain>/chain.db and the request dies as an
        # unhandled 503 (the ait-hub residual: ~5.1k outside hits each logged
        # as an unhandled error). Answer the 400 contract
        # RPC-ACCT-UNKNOWN-CHAIN-1 shipped, at debug: one stale poller must
        # not fill the journal or feed the error alert.
        chain_id_param = request.query_params.get("chain_id")
        if chain_id_param and chain_id_param not in get_supported_chains():
            metrics_registry.increment("rpc_requests_total")
            metrics_registry.increment("rpc_client_errors_total")
            _app_logger.debug(
                "Rejected unsupported chain_id %r: %s %s from %s (UA: %s)",
                chain_id_param,
                method,
                path_with_qs,
                client_host,
                user_agent,
            )
            response = JSONResponse(status_code=400, content={"detail": f"Unsupported chain_id: {chain_id_param}"})
            await response(scope, receive, send)
            return
        # #1710: quarantine gate — structured 503 on chain-state endpoints
        # while any served chain.db is quarantined.
        refusal = _chain_quarantine_refusal(method, path, path_with_qs, client_host, user_agent)
        if refusal is not None:
            await refusal(scope, receive, send)
            return
        status_code = 500
        response_started = False

        async def send_wrapper(message: Message) -> None:
            nonlocal status_code, response_started
            if message["type"] == "http.response.start":
                status_code = message["status"]
                response_started = True
            await send(message)

        try:
            await self.app(scope, receive, send_wrapper)
        except HTTPException:
            raise
        # ASGI boundary must log+metric any unhandled downstream error
        except Exception as exc:  # noqa: BLE001
            duration = time.perf_counter() - start
            metrics_registry.increment("rpc_unhandled_errors_total")
            _app_logger.exception(
                f"Unhandled error in request: {method} {path_with_qs} from {client_host} (UA: {user_agent})",
                extra={
                    "method": method,
                    "path": path_with_qs,
                    "client_host": client_host,
                    "user_agent": user_agent,
                    "error": str(exc),
                    "duration_ms": round(duration * 1000, 2),
                },
            )
            if response_started:
                raise
            response = JSONResponse(status_code=503, content={"detail": "Internal server error"})
            await response(scope, receive, send)
            return
        duration = time.perf_counter() - start
        metrics_registry.observe("rpc_request_duration_seconds", duration)
        metrics_registry.increment("rpc_requests_total")
        _log_request_outcome(method, path, path_with_qs, client_host, user_agent, status_code, duration)


def _log_request_outcome(
    method: str, path: str, path_with_qs: str, client_host: str, user_agent: str, status_code: int, duration: float
) -> None:
    if status_code >= 500:
        metrics_registry.increment("rpc_server_errors_total")
        _app_logger.error(
            "Server error: %s %s from %s (UA: %s) → %d (%.1fms)",
            method,
            path_with_qs,
            client_host,
            user_agent,
            status_code,
            duration * 1000,
        )
    elif status_code >= 400:
        # The counter stays exact for every client error — alerts read
        # it — only the log level differs for an expected miss. An expected
        # account miss drops to DEBUG (#4579): the authority-balance scraper
        # probes validator identities every minute and validators that never
        # received funds legitimately have no account row, so the INFO line
        # was ~1440 journal lines/day/node of pure noise that logcheck then
        # mailed. tx/escrow expected misses stay at INFO — they probe rarely.
        metrics_registry.increment("rpc_client_errors_total")
        if method == "GET" and status_code == 404 and _ACCOUNT_MISS_PATH.fullmatch(path):
            log = _app_logger.debug
        elif _expected_get_404(method, status_code, path):
            log = _app_logger.info
        else:
            log = _app_logger.warning
        log(
            "Client error: %s %s from %s (UA: %s) → %d (%.1fms)",
            method,
            path_with_qs,
            client_host,
            user_agent,
            status_code,
            duration * 1000,
        )


def _evict_rejected_mempool_entries() -> int:
    """Drop pending entries whose tx_hash has a terminal ``rejected`` row.

    R14-M1 (#1248): apply-rejected transactions keep their (sender, nonce)
    slot until ``mempool_entry_ttl`` — up to an hour of sender stall, and on
    the memory backend gossip re-feeds them across restarts. Rejection rows
    are chain.db service state propagated via block_metadata, so this sweep
    releases the slot fleet-wide without a mempool-store schema change.
    """
    from sqlmodel import select

    from .base_models import Transaction
    from .database import session_scope
    from .mempool import get_mempool

    mempool = get_mempool()
    chains = {settings.chain_id} | {c.strip() for c in settings.supported_chains.split(",") if c.strip()}
    removed = 0
    for chain_id in chains:
        try:
            pending = mempool.pending_tx_hashes(chain_id)
            if not pending:
                continue
            dead: set[str] = set()
            hashes = sorted(pending)
            with session_scope(chain_id) as session:
                for i in range(0, len(hashes), 500):
                    chunk = hashes[i : i + 500]
                    rows = session.exec(
                        select(Transaction.tx_hash).where(
                            Transaction.chain_id == chain_id,
                            Transaction.status == "rejected",
                            Transaction.tx_hash.in_(chunk),  # type: ignore[attr-defined]
                        )
                    ).all()
                    dead.update(rows)
            for tx_hash in dead:
                if mempool.remove(tx_hash, chain_id):
                    removed += 1
        # per-chain isolation: one bad chain must not stall the sweep
        except Exception as exc:  # noqa: BLE001
            # One unreachable/foreign chain must not stall the others.
            _app_logger.debug("Rejected-entry sweep skipped chain %s: %s", chain_id, exc)
    return removed


def _refresh_block_height_gauge(supported_chains: str) -> None:
    """Set ``blockchain_block_height`` from chain.db head at scrape time.

    The gauge is registered on the default prometheus registry at import, so
    every process serving ``/metrics`` exports it — but only the consensus
    process ever calls ``.set()`` (poa_commit). On the rpc process the series
    sat at a fabricated 0 forever (#2409). Reading the sealed head here makes
    the rpc series truthful; a scrape-time DB miss leaves the gauge untouched
    rather than writing a fake value.
    """
    from sqlmodel import col, func, select

    from .base_models import Block
    from .database import session_scope
    from .metrics import block_height

    chains = {settings.chain_id} | {c.strip() for c in supported_chains.split(",") if c.strip()}
    head = 0
    for chain_id in chains:
        try:
            with session_scope(chain_id) as session:
                row = session.exec(select(func.max(col(Block.height))).where(Block.chain_id == chain_id)).first()
            if row:
                head = max(head, int(row))
        # per-chain isolation, same as the sweep above
        except Exception as exc:  # noqa: BLE001
            _app_logger.debug("block_height gauge refresh skipped chain %s: %s", chain_id, exc)
    if head:
        block_height.set(head)


def _pending_sealed_twin_key(tx: dict[str, Any]) -> tuple[str, str, str, int, str] | None:
    """Content key matching a pooled unsigned tx to its sealed twin.

    Unsigned protocol writes pool under their admission hash; the proposer
    rewrites the envelope at seal time (signature/value/tx_hash fields), so
    the chain records a different tx_hash and hash-based reconcile never
    matches (#2649). The sealed row keeps sender/type/recipient/value and
    payload identical, so those fields identify the twin. Signed entries
    are already hash-stable, and payload-less transfers are excluded — two
    identical bare transfers must never evict each other.
    """
    import json

    if tx.get("signature") or tx.get("sig"):
        return None
    payload = tx.get("payload")
    if not isinstance(payload, dict) or not payload:
        return None
    sender = str(tx.get("from") or tx.get("sender") or "").lower()
    if not sender:
        return None
    raw_value = tx.get("value") if tx.get("value") is not None else tx.get("amount")
    try:
        value = int(raw_value) if raw_value is not None else 0
    except (TypeError, ValueError):
        return None
    return (
        sender,
        str(tx.get("type") or "TRANSFER"),
        str(tx.get("to") or tx.get("recipient") or "").lower(),
        value,
        json.dumps(payload, sort_keys=True, separators=(",", ":")),
    )


def _sealed_tx_twin_key(row: Any) -> tuple[str, str, str, int, str]:
    import json

    payload = row.payload
    if isinstance(payload, str):
        payload = json.loads(payload)
    return (
        str(row.sender).lower(),
        str(row.type),
        str(row.recipient).lower(),
        int(row.value or 0),
        json.dumps(payload or {}, sort_keys=True, separators=(",", ":")),
    )


def _pending_sealed_twin_keys(mempool: Any, chain_id: str) -> dict[tuple[str, str, str, int, str], str]:
    """Map sealed-twin content keys to pending tx_hashes for one chain."""
    twin_keys: dict[tuple[str, str, str, int, str], str] = {}
    for entry in mempool.list_transactions(chain_id):
        key = _pending_sealed_twin_key(entry.content)
        if key is not None:
            twin_keys[key] = entry.tx_hash
    return twin_keys


def _sealed_twin_hashes(session: Any, chain_id: str, twin_keys: dict[tuple[str, str, str, int, str], str]) -> set[str]:
    """Pending tx_hashes whose sealed twin is confirmed on ``chain_id``."""
    from sqlmodel import func, select

    from .base_models import Transaction

    senders = sorted({key[0] for key in twin_keys})
    rows = session.exec(
        select(Transaction)
        .where(
            Transaction.chain_id == chain_id,
            Transaction.status == "confirmed",
            Transaction.block_height.is_not(None),  # type: ignore[union-attr]
            func.lower(Transaction.sender).in_(senders),
        )
        .order_by(Transaction.id.desc())  # type: ignore[union-attr]
        .limit(5000)
    ).all()
    found: set[str] = set()
    for row in rows:
        twin_hash = twin_keys.get(_sealed_tx_twin_key(row))
        if twin_hash is not None:
            found.add(twin_hash)
    return found


def _reconcile_sealed_mempool_entries() -> int:
    """#1300 S2: evict pooled rows the chain has already sealed.

    A tx sealed by a block (e.g. via a peer's proposal this node imported)
    can linger in the local pool until drain/TTL — the next local proposal
    would re-process it as a duplicate. reconcile_sealed removes exactly the
    rows whose chain-side Transaction record is confirmed with a real
    block_height; pending/rejected/pre-registered rows are untouched.
    """
    from sqlmodel import select

    from .base_models import Transaction
    from .database import session_scope
    from .mempool import get_mempool

    mempool = get_mempool()
    chains = {settings.chain_id} | {c.strip() for c in settings.supported_chains.split(",") if c.strip()}
    removed = 0
    for chain_id in chains:
        try:
            pending = mempool.pending_tx_hashes(chain_id)
            if not pending:
                continue
            twin_keys = _pending_sealed_twin_keys(mempool, chain_id)
            sealed: set[str] = set()
            hashes = sorted(pending)
            with session_scope(chain_id) as session:
                for i in range(0, len(hashes), 500):
                    chunk = hashes[i : i + 500]
                    rows = session.exec(
                        select(Transaction.tx_hash).where(
                            Transaction.chain_id == chain_id,
                            Transaction.status == "confirmed",
                            Transaction.block_height.is_not(None),  # type: ignore[union-attr]
                            Transaction.tx_hash.in_(chunk),  # type: ignore[attr-defined]
                        )
                    ).all()
                    sealed.update(rows)
                if twin_keys:
                    sealed.update(_sealed_twin_hashes(session, chain_id, twin_keys))
            if sealed:
                removed += mempool.reconcile_sealed(chain_id, sealed)
        # per-chain isolation: one bad chain must not stall the sweep
        except Exception as exc:  # noqa: BLE001
            # One unreachable/foreign chain must not stall the others.
            _app_logger.debug("Sealed-reconcile sweep skipped chain %s: %s", chain_id, exc)
    return removed


async def _sweep_mempool_forever() -> None:
    """Periodically drop mempool entries that have aged past the TTL.

    Capacity eviction only fires at mempool_max_size, and drain() only runs when
    this host proposes a block. A follower does neither, so a transaction whose
    peer fan-out failed sits in its mempool indefinitely -- and with the sqlite
    backend, across restarts too. This is the only path that reclaims those.
    """
    from .mempool import get_mempool

    interval = max(1, settings.mempool_eviction_interval)
    ttl = settings.mempool_entry_ttl
    while True:
        await asyncio.sleep(interval)
        try:
            removed = get_mempool().evict_expired(ttl)
            if removed:
                _app_logger.info("Mempool sweeper evicted %d entries older than %ds", removed, ttl)
            rejected_removed = _evict_rejected_mempool_entries()
            if rejected_removed:
                _app_logger.info("Mempool sweeper evicted %d apply-rejected entries", rejected_removed)
            sealed_removed = _reconcile_sealed_mempool_entries()
            if sealed_removed:
                _app_logger.info("Mempool sweeper reconciled %d already-sealed entries", sealed_removed)
            from .database import ensure_chain_db_healthy

            for cid in get_supported_chains():
                ensure_chain_db_healthy(cid)
        except asyncio.CancelledError:
            raise
        # a sweep failure must never end the loop; next tick retries
        except Exception as e:  # noqa: BLE001
            # A sweep failure must never end the loop; the next tick retries.
            _app_logger.warning("Mempool sweep failed: %s", e)


def _start_mempool_sweeper() -> asyncio.Task[None] | None:
    """Start the staleness sweeper, unless the TTL disables it.

    Owned by the RPC app rather than main.py: aitbc-blockchain-rpc runs with
    --workers N, so the caller starts this only on the worker holding the
    per-host sweeper leader lock (rpc/sweeper_leader.py) — exactly one
    sweeper exists per host. A second sweeper would only double-count the
    eviction metrics anyway: both processes share the same mempool store.
    """
    if settings.mempool_entry_ttl <= 0:
        _app_logger.info("Mempool staleness sweeper disabled (mempool_entry_ttl <= 0)")
        return None
    _app_logger.info(
        "Mempool staleness sweeper started: ttl=%ds interval=%ds",
        settings.mempool_entry_ttl,
        settings.mempool_eviction_interval,
    )
    return create_task_with_logging(_sweep_mempool_forever(), name="mempool-sweeper")


async def _init_escrow_mempool() -> None:
    """Escrow manager load + mempool backend init + sealed reconcile."""
    from .contracts.escrow import create_escrow_manager

    escrow_manager = create_escrow_manager()
    await escrow_manager.load_from_db()
    init_mempool(
        backend=settings.mempool_backend,
        db_url=settings.mempool_db_url,
        max_size=settings.mempool_max_size,
        min_fee=settings.min_fee,
    )
    # #1300 S2: one-shot sealed reconciliation at startup — rows sealed while
    # this process was down must not be re-drained into a proposal.
    try:
        sealed_removed = _reconcile_sealed_mempool_entries()
        if sealed_removed:
            _app_logger.info("Startup sealed-reconcile evicted %d already-sealed mempool entries", sealed_removed)
    # startup reconcile is non-fatal; mempool backend is pluggable
    except Exception as exc:  # noqa: BLE001
        _app_logger.warning("Startup sealed-reconcile failed (non-fatal): %s", exc)


async def _init_gossip_backend() -> None:
    _app_logger.info(
        "Initializing gossip backend: %s, url: %s",
        settings.gossip_backend,
        _sanitize_url(settings.gossip_broadcast_url or ""),
    )
    _backend = create_backend(
        settings.gossip_backend,
        broadcast_url=settings.gossip_broadcast_url,
        websocket_url=settings.gossip_websocket_url,
        mesh_peer_urls=settings.mesh_peer_url_list(),
    )
    await gossip_broker.set_backend(_backend)


def _init_island_and_chain_manager(default_chain_id: str) -> None:
    try:
        node_id = os.getenv("NODE_ID", "unknown-node")
        default_island_id = os.getenv(
            "DEFAULT_ISLAND_ID",
            f"{settings.supported_chains.split(',')[0].strip() or settings.chain_id}-island",
        )
        create_island_manager(node_id, default_island_id, default_chain_id)
    # island manager init is non-fatal at startup
    except Exception as e:  # noqa: BLE001
        _app_logger.error("Failed to initialize island manager: %s", e)

    # v0.6.4: Initialize MultiChainManager in the RPC service so that
    # /rpc/chains and /rpc/chains/start|stop endpoints work without the
    # separate blockchain-node service process.
    try:
        from .network.multi_chain_manager import base_ports_from_env, create_multi_chain_manager

        _mcm_chain_id = default_chain_id
        base_db_path = Path(settings.get_db_path(_mcm_chain_id))
        base_rpc_port, base_p2p_port = base_ports_from_env()
        create_multi_chain_manager(
            default_chain_id=_mcm_chain_id,
            base_db_path=base_db_path,
            base_rpc_port=base_rpc_port,
            base_p2p_port=base_p2p_port,
        )
        _app_logger.info("Multi-chain manager initialized in RPC service")
        # #4129: every --workers N worker runs this lifespan, so each gets
        # its own MCM — mgr.start() drives the shared-registry reconcile
        # loop that applies peer stop requests and dead-owner detection.
        from .network.multi_chain_manager import get_multi_chain_manager

        _mcm = get_multi_chain_manager()
        if _mcm is not None:
            create_task_with_logging(_mcm.start(), name="multi_chain_manager")
    # multi-chain manager init is non-fatal at startup
    except Exception as e:  # noqa: BLE001
        _app_logger.warning("Failed to initialize multi-chain manager: %s", e)


def _init_proposers(block_production_enabled: bool) -> list[Any]:
    proposers: list[Any] = []
    if not (block_production_enabled and settings.proposer_id):
        return proposers
    # Outside the try below: that block turns any failure into a warning and carries on,
    # which is how a node with no usable key still went on to append unsigned blocks.
    from .proposer_identity import assert_can_sign

    assert_can_sign(settings.proposer_id, settings.proposer_key, settings.keystore_path)

    try:
        from .consensus import PoAProposer, ProposerConfig

        supported_chains = [c.strip() for c in settings.supported_chains.split(",") if c.strip()]
        if not supported_chains and settings.chain_id:
            supported_chains = [settings.chain_id]
        for chain_id in supported_chains:
            proposer_config = ProposerConfig(
                chain_id=chain_id,
                proposer_id=settings.proposer_id,
                interval_seconds=settings.block_time_seconds,
                max_block_size_bytes=settings.max_block_size_bytes,
                max_txs_per_block=settings.max_txs_per_block,
                default_peer_rpc_url=settings.default_peer_rpc_url,
            )
            proposer = PoAProposer(config=proposer_config, session_factory=session_scope)
            set_poa_proposer(proposer)
            create_task_with_logging(proposer.start(), name="poa_proposer_start")
            proposers.append(proposer)
    # proposer init is non-fatal at startup
    except Exception as e:  # noqa: BLE001
        _app_logger.warning("Failed to initialize PoA proposer for mining: %s", e)
    return proposers


def _init_balance_tracker() -> None:
    try:
        from .services.balance_tracker import init_balance_tracker

        init_balance_tracker(session_scope)
    # balance tracker init is non-fatal at startup
    except Exception as e:  # noqa: BLE001
        _app_logger.warning("Failed to initialize balance tracker: %s", e)


def _init_lazy_counter_series() -> None:
    """#4457: pre-materialise labelled counter children the fleet alerts
    rate/increase over. A lazily-born series' first event is invisible to
    Prometheus (no sample to count), so the known-label counters get their
    children at 0 here; the open-label counters are covered rule-side by
    series-birth clauses in aitbc_rules.yml."""
    try:
        from .messaging_metrics import preinitialise_messaging_read_series
        from .metrics import preinitialise_broadcast_skip_series

        preinitialise_messaging_read_series()
        preinitialise_broadcast_skip_series()
    # metric pre-init is non-fatal at startup
    except Exception as e:  # noqa: BLE001
        _app_logger.warning("Failed to pre-initialise metric series: %s", e)


def _init_cross_chain_bridge() -> None:
    # Initialize cross-chain bridge (enables /rpc/bridge/* endpoints)
    try:
        from .cross_chain.bridge import (
            BridgeProductionSafetyError,
            get_cross_chain_bridge,
            init_cross_chain_bridge,
        )

        init_cross_chain_bridge(session_scope)
        bridge = get_cross_chain_bridge()
        if bridge:
            bridge.ensure_supported_chain_validators()
            _app_logger.info("Bridge validator backfill completed")
            create_task_with_logging(bridge.start_finalizer(), name="bridge_release_finalizer")
            _app_logger.info("Bridge release finalizer started")
        _app_logger.info("Cross-chain bridge initialized")
    except BridgeProductionSafetyError:
        # Production safety misconfiguration is fatal: refuse to start a node that
        # could move value with security controls disabled.
        raise
    # bridge init is non-fatal at startup; safety errors re-raise above
    except Exception as e:  # noqa: BLE001
        _app_logger.warning("Failed to initialize cross-chain bridge: %s", e)


async def _start_lease_tracker() -> None:
    try:
        await lease_tracker.start()
        node_type = "hub" if settings.blockchain_mode == "hub" else "follower"
        _app_logger.info("Lease tracker started on %s node (RPC service)", node_type)
    # lease tracker start is non-fatal in the RPC service
    except Exception as e:  # noqa: BLE001
        _app_logger.error("Failed to start lease tracker in RPC service: %s", e)


def _start_sweepers() -> tuple[Any, Any, Any, Any]:
    """Per-host sweeper leadership (#832): under --workers N every worker runs
    this lifespan, so exactly one leads via a flock beside chain.db and
    starts the sweepers; the rest skip.

    Returns ``(sweeper_leader_fd, mempool_sweeper, settlement_sweeper, stake_phantom_sweeper)``."""
    from .rpc.sweeper_leader import try_acquire_sweeper_leadership
    from .rpc.escrow_settlement_sweeper import start_settlement_sweeper
    from .rpc.stake_phantom_sweeper import start_stake_phantom_sweeper

    sweeper_leader_fd = try_acquire_sweeper_leadership()
    if sweeper_leader_fd is None:
        _app_logger.info("Sweeper leadership held by another RPC worker: mempool and settlement sweepers not started here")
        return sweeper_leader_fd, None, None, None
    return sweeper_leader_fd, _start_mempool_sweeper(), start_settlement_sweeper(), start_stake_phantom_sweeper()


async def _await_bounded(coro: Any, timeout: float, timeout_text: str, error_text: str) -> None:
    try:
        await asyncio.wait_for(coro, timeout=timeout)
    except asyncio.TimeoutError:
        _app_logger.warning(timeout_text)
    # shutdown step must not abort remaining cleanup
    except Exception as exc:  # noqa: BLE001
        _app_logger.warning(error_text, exc)


async def _shutdown_node(
    proposers: list[Any], mempool_sweeper: Any, settlement_sweeper: Any, stake_phantom_sweeper: Any, sweeper_leader_fd: Any
) -> None:
    from .rpc.sweeper_leader import release_sweeper_leadership

    release_sweeper_leadership(sweeper_leader_fd)
    for sweeper in (mempool_sweeper, settlement_sweeper, stake_phantom_sweeper):
        if sweeper is not None:
            sweeper.cancel()
            try:
                await asyncio.wait_for(sweeper, timeout=2.0)
            except (asyncio.CancelledError, asyncio.TimeoutError):
                pass
    for proposer in proposers:
        await _await_bounded(
            proposer.stop(),
            10.0,
            "PoA proposer stop timed out during shutdown",
            "Failed to stop PoA proposer during shutdown: %s",
        )
    await _await_bounded(
        gossip_broker.shutdown(),
        10.0,
        "Gossip broker shutdown timed out during shutdown",
        "Failed to shut down gossip broker: %s",
    )
    # #3837: cached tx fan-out backends hold one websocket per mesh peer —
    # close them with the app instead of leaking sockets past shutdown.
    from .rpc.transactions import close_peer_fanout_backends

    await _await_bounded(
        close_peer_fanout_backends(),
        5.0,
        "Tx fan-out backend shutdown timed out during shutdown",
        "Failed to shut down tx fan-out backends: %s",
    )
    await _await_bounded(
        shutdown_chain_brokers(timeout=4.0),
        8.0,
        "Per-chain gossip broker shutdown timed out during shutdown",
        "Failed to shut down per-chain gossip brokers: %s",
    )
    await _await_bounded(
        lease_tracker.stop(),
        5.0,
        "Lease tracker stop timed out during shutdown",
        "Failed to stop lease tracker: %s",
    )
    _app_logger.info("Blockchain node stopped")


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    # Sync handlers run on the anyio threadpool since the async->def
    # conversion (#724) — the default 40-token limiter queues requests at
    # ~40-way concurrency, reintroducing the serialization the conversion
    # removed. Size it for the rpc burst profile.
    to_thread.current_default_thread_limiter().total_tokens = 200
    # Publish the main loop so sync REST handlers can schedule tx peer
    # fan-out onto it (#1215) — threadpool workers have no running loop.
    from .rpc.transactions import set_peer_fanout_loop

    set_peer_fanout_loop(asyncio.get_running_loop())
    # Resolve the chain id before any database file is opened: an unconfigured
    # node must refuse to start rather than fall back to a hard-coded chain.
    # CHAIN_ID (settings.chain_id) is the node's own chain and wins over the
    # supported_chains list — that matches what init_db() did before, when it
    # resolved settings.chain_id directly.
    default_chain_id = settings.chain_id.strip() or settings.supported_chains.split(",")[0].strip() or resolve_chain_id()
    init_db(default_chain_id)
    await _init_escrow_mempool()
    await _init_gossip_backend()
    _init_island_and_chain_manager(default_chain_id)
    block_production_enabled = _effective_block_production_enabled()
    proposers = _init_proposers(block_production_enabled)
    _init_balance_tracker()
    _init_cross_chain_bridge()
    _init_lazy_counter_series()

    # Consolidated startup summary
    _app_logger.info(
        "Blockchain node started: chains=%s mode=%s role=%s hardware=%s block_prod=%s",
        settings.supported_chains,
        settings.blockchain_mode,
        settings.market_role,
        settings.hardware_profile,
        block_production_enabled,
    )
    # #1723: one greppable line so an operator can compare this node's
    # effective consensus pins against its peers without calling /health.
    _app_logger.info("Consensus config digest: %s", consensus_config_digest())

    await _start_lease_tracker()

    sweeper_leader_fd, mempool_sweeper, settlement_sweeper, stake_phantom_sweeper = _start_sweepers()

    try:
        yield
    finally:
        # Bounded shutdown so systemd does not need the full 90s stop timeout.
        # The backends are responsible for fast cleanup; the waits here are a
        # safety net for any component that still blocks.
        try:
            await asyncio.wait_for(
                _shutdown_node(proposers, mempool_sweeper, settlement_sweeper, stake_phantom_sweeper, sweeper_leader_fd),
                timeout=18.0,
            )
        except asyncio.TimeoutError:
            _app_logger.warning("Blockchain node shutdown did not complete within 18s; systemd will kill the process")


def _foreign_chain_db_error(request: Request, exc: Exception) -> JSONResponse:
    # Fixed detail — the exception text names internal lists/env vars.
    _app_logger.error("foreign chain db open refused for request %s: %s", request.url.path, exc)
    return JSONResponse(status_code=403, content={"detail": "chain not served by this node"})


def create_app() -> FastAPI:
    configure_logging(level="INFO", service_name=_rpc_log_service_name(), to_file=True)
    app = FastAPI(title="AITBC Blockchain Node", version="v0.2.2", lifespan=lifespan)
    # #4303: literal NaN/Infinity in a JSON body must 422, not 500 — the
    # public RPC has ~85 write routes and previously had no safe handler.
    register_request_validation_error_handler(app)

    @app.exception_handler(ChainIdNotConfigured)
    def _chain_id_not_configured(request: Request, exc: ChainIdNotConfigured) -> JSONResponse:
        return JSONResponse(status_code=503, content={"detail": str(exc)})

    @app.exception_handler(ChainDbMissingError)
    def _chain_db_missing(request: Request, exc: ChainDbMissingError) -> JSONResponse:
        _app_logger.error("chain db missing for request %s: %s", request.url.path, exc)
        return JSONResponse(status_code=503, content={"detail": "chain db missing"})

    app.add_exception_handler(ForeignChainDbError, _foreign_chain_db_error)

    app.add_middleware(RequestLoggingMiddleware)
    app.add_middleware(GZipMiddleware, minimum_size=1000)
    # Cap request bodies (#1547): the RPC surface had no app-level limit, so
    # any POST body was buffered unbounded. /import-chain legitimately
    # carries a full chain export (admin-gated via verify_rpc_api_key +
    # require_admin_signature) — it gets its own configurable ceiling via
    # prefix_size_limits instead of a blanket exemption (#3908).
    app.add_middleware(
        RequestValidationMiddleware,
        max_request_size=10 * 1024 * 1024,
        prefix_size_limits={
            "/rpc/import-chain": settings.import_chain_max_bytes,
            "/v1/import-chain": settings.import_chain_max_bytes,
        },
    )
    # app.add_middleware(RateLimitMiddleware, max_requests=100000, window_seconds=60)
    setup_cors(
        app,
        allow_origins=settings.cors_origins,
        allow_credentials=False,
        allow_methods=["GET", "POST", "OPTIONS"],
        allow_headers=["Content-Type", "Authorization", "X-API-Key"],
    )
    # #3122: wildcard ACAO is fine for reads; writes must not be drivable
    # cross-origin from arbitrary origins (join-key minting, tx submission).
    app.add_middleware(WildcardWriteCORSGate)
    # Added last so it wraps everything, including the websocket router: this is
    # the only app here serving /rpc/market/*, so it takes that alias too.
    app.add_middleware(LegacyPathRewriteMiddleware)
    app.include_router(rpc_router, prefix="/rpc", tags=["rpc"])
    # Also mount the RPC router under /v1 so the public API examples
    # (e.g. /v1/blocks/{height}) work against the blockchain node directly.
    app.include_router(rpc_router, prefix="/v1", tags=["v1"])
    app.include_router(websocket_router, prefix="/rpc")
    app.include_router(escrow_router, prefix="/rpc")
    if market_router:
        app.include_router(market_router, prefix="/rpc", tags=["market"])
    metrics_router = APIRouter()

    @metrics_router.get("/metrics", response_class=PlainTextResponse, tags=["metrics"], summary="Prometheus metrics")
    async def metrics() -> PlainTextResponse:
        # MSG-6: refresh the derived messaging-index gauges lazily at scrape
        # time. Never raises — collect_all logs and skips a broken chain.
        # Off the event loop: a cold checkpoint digest over ~100k envelopes
        # takes tens of seconds (measured in the MSG-6 report).
        from starlette.concurrency import run_in_threadpool

        from .messaging_metrics import collect_all

        await run_in_threadpool(collect_all, [c.strip() for c in settings.supported_chains.split(",") if c.strip()])
        await run_in_threadpool(_refresh_block_height_gauge, settings.supported_chains)
        default_metrics = generate_latest()
        legacy_metrics = metrics_registry.render_prometheus().encode()
        from .node_metrics_snapshot import with_node_snapshot

        legacy_metrics = await run_in_threadpool(with_node_snapshot, legacy_metrics)
        if legacy_metrics.strip():
            content = default_metrics + b"\n" + legacy_metrics
        else:
            content = default_metrics
        return PlainTextResponse(content=content, media_type=CONTENT_TYPE_LATEST)

    @metrics_router.get("/health", tags=["health"], summary="Health check")
    def health() -> dict[str, Any]:
        return {
            "status": "ok",
            "supported_chains": [c.strip() for c in settings.supported_chains.split(",") if c.strip()],
            "proposer_id": settings.proposer_id,
            "node_wallet": get_node_wallet_address(),
            # #1710: liveness stays 200 during quarantine, but a monitor
            # keyed on /health can still see consensus participation state.
            "quarantined_chains": _quarantined_chain_ids(),
            # #1723: comparable digest of effective consensus pins/flags —
            # a serial arm diffs this across validators before arming.
            "consensus_config_digest": consensus_config_digest(),
            # #4053: sanitized mempool backend+store identity — ops diffs
            # producer vs rpc/p2p to confirm the shared-store assumption.
            "mempool": mempool_store_identity(),
        }

    @metrics_router.get("/ready", tags=["health"], summary="Readiness probe")
    async def ready() -> Response:
        """503 while an enabled required feature is unavailable.

        Required for every node: its chain database and a non-empty chain set.
        When block production is enabled the node must additionally hold the
        key for its declared proposer identity — the same gate startup applies,
        re-evaluated so a node whose key later goes missing stops receiving
        traffic instead of proposing blocks it cannot sign.
        """
        from aitbc.health_checks import run_readiness_checks

        checks = _readiness_checks()
        failed = await asyncio.to_thread(run_readiness_checks, checks)
        if failed:
            return _not_ready_response(failed)
        return JSONResponse(
            status_code=200,
            content={"status": "ready", "service": "blockchain-node", "checks": sorted(checks)},
        )

    app.include_router(metrics_router)

    @app.get(
        "/agent/genesis.json",
        tags=["bootstrap"],
        summary="Canonical genesis document (public join bootstrap)",
    )
    def agent_genesis_json(chain_id: str | None = None) -> Response:
        """Serve the genesis document advertised as ``genesis_json_url`` by
        ``/rpc/network-info`` and ``/rpc/join`` — see ``_agent_genesis_document``
        for the serving semantics (#2759)."""
        return _agent_genesis_document(chain_id)

    _register_agent_public_routes(app)

    return app


def _register_agent_public_routes(app: FastAPI) -> None:
    """Mount the public ``/agent/*`` bootstrap routes (#2759, #2765).

    Kept out of ``create_app`` so the factory stays under the C901 ratchet;
    the routes themselves are thin delegates to module-level helpers.
    """

    @app.get(
        "/agent/bootstrap.env",
        tags=["bootstrap"],
        summary="Sanitized public bootstrap env (join bootstrap)",
    )
    def agent_bootstrap_env() -> Response:
        """Serve the bootstrap env advertised as ``bootstrap_env_url`` by
        ``/rpc/network-info`` and ``/rpc/join`` — see
        ``_agent_bootstrap_env_document`` for the serving semantics (#2765)."""
        return _agent_bootstrap_env_document()

    @app.get(
        "/agent/openapi.json",
        tags=["bootstrap"],
        summary="This service's OpenAPI document",
        include_in_schema=False,
    )
    def agent_openapi_json() -> Response:
        """Serve this app's own OpenAPI document at the ``docs_url`` advertised
        by ``/rpc/network-info`` — see ``_agent_openapi_document`` (#2765)."""
        return _agent_openapi_document(app)


def _agent_genesis_document(chain_id: str | None) -> Response:
    """Read ``DATA_DIR/data/<chain_id>/genesis.json`` and return it as JSON.

    Public bootstrap data by design — the document carries allocations and
    claimed roots, no key material, and joining nodes fetch it before
    holding any credential. Public hubs front this path in nginx with a
    static ``/etc/aitbc/genesis.json`` copy; serving it from the app keeps
    the advertised URL working on the raw RPC port and on hosts without
    that vhost (#2759). ``?chain_id=`` selects a supported chain; the
    default is the node's configured chain.
    """
    from aitbc.constants import DATA_DIR

    cid = chain_id or resolve_chain_id()
    if chain_id and cid not in get_supported_chains():
        raise HTTPException(status_code=404, detail=f"unknown chain_id: {cid}")
    genesis_path = DATA_DIR / "data" / cid / "genesis.json"
    if not genesis_path.is_file():
        raise HTTPException(status_code=404, detail=f"no genesis document for chain_id={cid}")
    try:
        document = json.loads(genesis_path.read_text())
    except (OSError, ValueError) as exc:
        _app_logger.error("genesis document unreadable at %s: %s", genesis_path, exc)
        raise HTTPException(status_code=500, detail="genesis document unreadable") from exc
    return JSONResponse(content=document)


# Same denylist scripts/genesis/render-bootstrap-env.sh enforces before publishing
# /etc/aitbc/bootstrap.env — belt-and-braces so a mis-rendered file can never
# be served even if the ops gate is bypassed (#2765).
_BOOTSTRAP_ENV_DENYLIST = re.compile(r"PROPOSER_KEY|VALIDATOR_KEYS|SECRET_KEY|COORDINATOR_API_KEY|BLOCKCHAIN_RPC_API_KEY")


def _agent_bootstrap_env_document() -> Response:
    """Serve ``CONFIG_DIR/bootstrap.env`` — the sanitized file rendered by
    ``scripts/genesis/render-bootstrap-env.sh``.

    ``/rpc/network-info`` and ``/rpc/join`` advertise
    ``{base}/agent/bootstrap.env`` and the join flow curls it into
    ``/etc/aitbc/blockchain.env``; only the public hub's nginx vhost served
    the path, so on the raw RPC port and on hosts without that vhost the
    advertised URL 404'd (#2765 — same defect class as #2759). The file is
    public by design: an allowlist-rendered copy carrying no key material.
    Missing file → 404 (non-hub nodes legitimately have none).
    """
    from aitbc.constants import CONFIG_DIR

    env_path = CONFIG_DIR / "bootstrap.env"
    if not env_path.is_file():
        raise HTTPException(status_code=404, detail="no bootstrap.env rendered on this node")
    try:
        body = env_path.read_text()
    except OSError as exc:
        _app_logger.error("bootstrap.env unreadable at %s: %s", env_path, exc)
        raise HTTPException(status_code=500, detail="bootstrap.env unreadable") from exc
    if _BOOTSTRAP_ENV_DENYLIST.search(body):
        _app_logger.error("bootstrap.env at %s contains key material — refusing to serve", env_path)
        raise HTTPException(status_code=500, detail="bootstrap.env failed the public-content gate")
    return PlainTextResponse(content=body)


def _agent_openapi_document(app: FastAPI) -> Response:
    """Return this app's own OpenAPI document.

    ``/rpc/network-info`` advertises ``docs_url = {base}/agent/openapi.json``;
    only the public hub's nginx vhost answered it (proxying the
    agent-coordinator spec). Serving the app's own schema keeps the
    advertised URL working on the raw RPC port and documents the API the
    caller actually reached (#2765). Public-host divergence is an nginx
    layer decision, unchanged here.
    """
    return JSONResponse(content=app.openapi())


def _check_chain_db() -> None:
    """Served chains' databases answer a trivial query and none is quarantined.

    #1740: a chain.db quarantined on an unrecoverable write error (disk
    full, I/O error) kept answering ``SELECT 1`` while every real write
    failed — /ready reported ready on a node that had silently exited
    consensus. Quarantine is checked first so the probe fails closed.
    """
    from .database import is_chain_db_quarantined

    for cid in get_supported_chains():
        if is_chain_db_quarantined(cid):
            raise RuntimeError(f"chain db quarantined: {cid}")
    from sqlalchemy import text

    with session_scope() as session:
        session.execute(text("SELECT 1"))


def _check_supported_chains() -> bool:
    """At least one chain is configured to be served."""
    return bool([c for c in settings.supported_chains.split(",") if c.strip()] or settings.chain_id)


def _readiness_checks() -> dict[str, Callable[[], object]]:
    """Checks /ready runs. #1711: when the engine heartbeat file is
    configured, readiness also requires a fresh "ready" heartbeat — a node
    whose gossip transport is dead (the v12-11 stall) reports not-ready
    instead of green."""
    checks: dict[str, Callable[[], object]] = {
        "database": _check_chain_db,
        "supported_chains": _check_supported_chains,
    }
    if settings.node_engine_ready_file:
        checks["node_engine"] = _check_node_engine_ready
    if _effective_block_production_enabled():
        checks["block_production"] = _check_can_sign
    return checks


def _check_node_engine_ready() -> None:
    """#1711: the consensus engine's heartbeat must be fresh and ready.

    Missing file, stale timestamp, malformed JSON, or any degraded
    component all fail closed — the engine either is not running, is
    shutting down, or cannot attest/import."""
    import time

    from .readiness import read_heartbeat

    path = settings.node_engine_ready_file
    data = read_heartbeat(path)
    if data is None:
        raise RuntimeError(f"node engine readiness file missing or unreadable: {path}")
    ts = data.get("ts")
    if not isinstance(ts, (int, float)):
        raise RuntimeError("node engine readiness file has no timestamp")
    age = time.time() - float(ts)
    if age > settings.node_engine_ready_max_age_seconds:
        raise RuntimeError(f"node engine readiness heartbeat is stale ({age:.0f}s old)")
    if data.get("status") != "ready":
        degraded = {
            name: comp.get("detail", comp.get("ok"))
            for name, comp in (data.get("components") or {}).items()
            if not comp.get("ok")
        }
        raise RuntimeError(f"node engine reports degraded readiness: {degraded}")


def _check_can_sign() -> None:
    """The node still controls the key for its declared proposer identity."""
    from .proposer_identity import assert_can_sign

    assert_can_sign(settings.proposer_id, settings.proposer_key, settings.keystore_path)


app = create_app()
