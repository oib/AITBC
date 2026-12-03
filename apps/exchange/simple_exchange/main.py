"""FastAPI wrapper around the existing simple_exchange handlers.

This replaces the stdlib ``http.server`` backend with FastAPI. The existing
``ExchangeAPIHandler`` is reused via a thin request/response adapter so the
business logic (B1/B2/B3 fixes) is preserved.
"""

import asyncio
import io
import json
import os
from collections.abc import AsyncIterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any, cast

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response

from aitbc.aitbc_logging import configure_logging, get_logger
from aitbc.async_tasks import create_task_with_logging
from aitbc.middleware import register_request_validation_error_handler
from .db import _OPS_ERRORS, init_db, purge_terminal_records, retention_settings
from .handlers import ExchangeAPIHandler
from .handlers.base import MAX_BODY_BYTES, BodyRejected, get_operation_ledger

configure_logging(level="INFO", service_name="exchange", to_file=True)
logger = get_logger(__name__)


class _HandlerHeaders(dict):
    """Case-insensitive header map that still has .get like BaseHTTPRequestHandler."""

    def __init__(self, mapping: dict[str, str]):
        super().__init__({k.lower(): v for k, v in mapping.items()})

    def get(self, key: str, default: str | None = None) -> str | None:  # type: ignore[override]
        return super().get(key.lower(), default)


class FastAPIRequestAdapter(ExchangeAPIHandler):
    """Adapts a FastAPI Request so ExchangeAPIHandler can dispatch unchanged."""

    def __init__(self, request: Request, method: str, body: bytes, raw_path: str):
        # Do not call BaseHTTPRequestHandler.__init__ — we do not need a server socket.
        self.request = request
        self.command = method
        # ETH-19B: the socket peer, for handlers that gate on client_address
        # (the internal settlement endpoint refused every caller while this
        # stayed unset — getattr returned None, _raw_peer_ip gave "", and the
        # loopback check failed closed). server.py runs uvicorn with
        # proxy_headers=False so scope["client"] is the wire peer, never an
        # X-Forwarded-For rewrite; a missing client stays ("", 0) so the gate
        # still fails closed.
        client = request.client
        self.client_address = (client.host, client.port) if client else ("", 0)
        # raw_path is the request target before Starlette collapses '//'.
        query = request.url.query
        self.path = raw_path + (f"?{query}" if query else "")
        headers = dict(request.headers.items())
        headers.setdefault("content-length", str(len(body)))
        # ponytail: BaseHTTPRequestHandler.headers is typed as email.message.Message in stubs.
        self.headers = cast(Any, _HandlerHeaders(headers))
        self.rfile = io.BytesIO(body)
        self.wfile: io.BytesIO = io.BytesIO()
        self._response_status = 200
        self._response_headers: list[tuple[str, str]] = []

    def send_response(self, code, message=None):
        self._response_status = code

    def send_header(self, keyword, value):
        self._response_headers.append((keyword, value))

    def end_headers(self):
        pass

    def send_error(self, code, message=None, explain=None):
        self._response_status = code
        self._response_headers = [("Content-Type", "application/json")]
        error_body = {"error": message or "Error"}
        self.wfile.write(json.dumps(error_body).encode())

    def get_response(self) -> Response:
        body = self.wfile.getvalue()
        headers = dict(self._response_headers)
        if "Content-Type" not in headers:
            headers["Content-Type"] = "application/json"
        return Response(content=body, status_code=self._response_status, headers=headers)


def _raw_path(request: Request) -> str:
    raw = request.scope.get("raw_path")
    decoded = ""
    if isinstance(raw, bytes | bytearray):
        decoded = raw.decode("latin-1").split("?", 1)[0]
    path = decoded or request.scope.get("path") or request.url.path
    # HTTPServer collapsed '//' before do_GET; keep '..' so that guard still 400s.
    if path.startswith(".."):
        return path
    while path.startswith("//"):
        path = path[1:]
    return path or "/"


# The legacy handlers are synchronous and do blocking I/O (SQLite, outbound
# HTTP). Running them inline would stall the event loop for every other
# request, so each dispatch runs on a bounded pool. Each handler opens and
# closes its own sqlite3 connection inside the call, which keeps every
# connection within its executing thread (check_same_thread stays valid).
_HANDLER_POOL = ThreadPoolExecutor(
    max_workers=int(os.environ.get("EXCHANGE_HANDLER_WORKERS", "8")),
    thread_name_prefix="exchange-handler",
)


def _body_too_large() -> Response:
    return Response(
        content=json.dumps({"error": f"Request body too large (max {MAX_BODY_BYTES} bytes)"}),
        status_code=413,
        media_type="application/json",
    )


async def _read_body_capped(request: Request, limit: int) -> bytes | None:
    """Read the request body under a hard byte ceiling; None when exceeded.

    #3908: ``request.body()`` buffered the whole body before the size check,
    # so a chunked upload paid its full size in memory before the 413. Only
    # ``limit`` bytes are ever retained now — but the stream is still fully
    # consumed, because answering 413 mid-upload resets the connection and
    # the client never sees the response (test_oversized_body_is_413)."""
    chunks: list[bytes] = []
    total = 0
    exceeded = False
    async for chunk in request.stream():
        total += len(chunk)
        if exceeded:
            continue
        if total > limit:
            exceeded = True
            chunks.clear()
            continue
        chunks.append(chunk)
    return None if exceeded else b"".join(chunks)


async def _dispatch(request: Request, method: str) -> Response:
    body = await _read_body_capped(request, MAX_BODY_BYTES)
    if body is None:
        return _body_too_large()
    adapter = FastAPIRequestAdapter(request, method, body, _raw_path(request))

    handler = {
        "GET": adapter.do_GET,
        "HEAD": adapter.do_HEAD,
        "POST": adapter.do_POST,
        "DELETE": adapter.do_DELETE,
        "OPTIONS": adapter.do_OPTIONS,
    }.get(method)
    if handler is None:
        return Response(status_code=405, content=b'{"error":"Method not allowed"}')

    loop = asyncio.get_running_loop()
    try:
        await loop.run_in_executor(_HANDLER_POOL, handler)
    except BodyRejected:
        # #3232: the reader already wrote the error response into the
        # adapter; nothing else may run for this request.
        pass
    response = adapter.get_response()
    if method == "HEAD":
        # HEAD mirrors GET's status/headers but must not carry a body.
        return Response(status_code=response.status_code, headers=dict(response.headers))
    return response


async def _retention_sweeper() -> None:
    """Periodic purge of terminal orders/trades (#3895).

    Runs off the event loop via ``asyncio.to_thread`` — the batched DELETEs
    are synchronous sqlite work and must not stall request handling. The
    first sweep waits a minute so boot isn't competing with it; intervals
    and windows come from ``retention_settings()`` (env-tunable).
    """
    await asyncio.sleep(60)
    while True:
        order_days, trade_days, interval, batch = retention_settings()
        try:
            deleted = await asyncio.to_thread(
                purge_terminal_records,
                order_retention_days=order_days,
                trade_retention_days=trade_days,
                batch_size=batch,
            )
            if any(deleted.values()):
                logger.info("Exchange retention sweep deleted rows: %s", deleted)
        except _OPS_ERRORS as e:  # the sweeper must never die on a transient DB error
            logger.warning("Exchange retention sweep failed: %s", e)
        await asyncio.sleep(interval)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """Initialize the exchange database on startup."""
    logger.info("Starting AITBC Exchange Service")
    init_db()
    # Expire stale pending operation rows — unreachable from a crash (ledger
    # writes share the domain transaction) but possible after a DB restore.
    get_operation_ledger().reconcile()
    sweeper = create_task_with_logging(_retention_sweeper(), name="exchange-retention-sweeper")
    try:
        yield
    finally:
        sweeper.cancel()
        try:
            await sweeper
        except asyncio.CancelledError:
            pass
        # Let in-flight handler threads finish their writes before exit.
        _HANDLER_POOL.shutdown(wait=True)
        logger.info("Shutting down AITBC Exchange Service")


app = FastAPI(
    title="AITBC Trade Exchange",
    description="Simple exchange service for AITBC",
    version="0.1.0",
    lifespan=lifespan,
)
# #1676: literal NaN/Infinity JSON must answer a serializable 422, not 500.
register_request_validation_error_handler(app)

# #3239: /health and /ready must NOT go through _dispatch/_HANDLER_POOL.
# Every handler — including price.json, which can block ~10s per CoinGecko
# or RPC call — shares the same 8-thread pool, so a few concurrent slow
# requests used to stall the liveness/readiness probes with them. These
# routes are registered BEFORE the /{full_path:path} catch-alls below, so
# they win the match and answer on the event loop. /ready runs only local
# checks (sqlite, filesystem, env) — see exchange_readiness().
_PROBE_CORS_HEADERS = {
    "Access-Control-Allow-Origin": "*",
    "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
    "Access-Control-Allow-Headers": "Content-Type",
}


@app.get("/health")
@app.get("/api/health")
async def health() -> JSONResponse:
    """Liveness probe — pool-independent (was ExchangeAPIHandler.health_check)."""
    return JSONResponse({"status": "ok", "timestamp": datetime.now(UTC).isoformat()}, headers=_PROBE_CORS_HEADERS)


@app.get("/ready")
@app.get("/api/ready")
async def ready() -> JSONResponse:
    """Readiness probe — same checks as ExchangeAPIHandler.ready_check,
    answered without occupying a handler-pool thread."""
    from .handlers.exchange import exchange_readiness

    status_code, payload = exchange_readiness()
    return JSONResponse(status_code=status_code, content=payload, headers=_PROBE_CORS_HEADERS)


@app.api_route("/{full_path:path}", methods=["GET", "HEAD", "OPTIONS"])
async def dispatch_read(request: Request, full_path: str) -> Response:
    """Public read routes (auth enforced inside handler where appropriate)."""
    return await _dispatch(request, request.method)


@app.api_route("/{full_path:path}", methods=["POST", "PUT", "DELETE"])
async def dispatch_write(request: Request, full_path: str) -> Response:
    """Write auth stays in ExchangeAPIHandler._require_api_key so unknown
    POST/DELETE still 404 instead of 401-before-route."""
    return await _dispatch(request, request.method)
