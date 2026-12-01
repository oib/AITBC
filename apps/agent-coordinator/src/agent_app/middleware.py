import time
from typing import Any

from fastapi import Request
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from aitbc.aitbc_logging import get_logger
from aitbc.auth import security_headers

from .monitoring.prometheus_metrics import performance_monitor

logger = get_logger(__name__)

_SKIP_PATHS = frozenset({"/health", "/ws/status", "/api/v1/agent/ws/status"})


class ObservabilityASGIMiddleware:
    """v0.6.5: Request/response logging + error metrics in one place.

    Pure ASGI rather than ``@app.middleware("http")``: the decorator path
    goes through ``BaseHTTPMiddleware``, which spawns an anyio task and
    copies contextvars on every request. Status is read off the
    ``http.response.start`` message via a send wrapper.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        request = Request(scope)
        method = request.method
        path = request.url.path
        if path in _SKIP_PATHS:
            await self.app(scope, receive, send)
            return
        start_time = time.time()
        status_code = 500

        async def send_wrapper(message: Message) -> None:
            nonlocal status_code
            if message["type"] == "http.response.start":
                status_code = message["status"]
            await send(message)

        try:
            await self.app(scope, receive, send_wrapper)
        except Exception as e:
            duration = time.time() - start_time
            logger.error(
                "REQUEST %s %s → 500 (unhandled: %s) [%.3fs]",
                method,
                path,
                e,
                duration,
                exc_info=True,
            )
            raise

        duration = time.time() - start_time

        # Record performance metrics — label by the matched route
        # *template*, never the raw path: random anonymous 404s and
        # per-agent/per-message URLs each minted a new series and the
        # registry never evicts, growing the process toward its MemoryMax
        # OOM-kill (#3452, same hole #3089 fixed in the library
        # middleware). FastAPI puts the route in scope["route"]; anything
        # unrouted collapses to "unmatched".
        endpoint = "unmatched"
        route = scope.get("route")
        route_path = getattr(route, "path", None) or getattr(route, "path_format", None)
        if route_path:
            endpoint = route_path

        performance_monitor.record_request(
            method=method,
            endpoint=endpoint,
            status_code=status_code,
            duration=duration,
        )

        # Structured logging — INFO for success, WARNING for 4xx, ERROR for 5xx
        if status_code >= 500:
            logger.error("REQUEST %s %s → %d [%.3fs]", method, path, status_code, duration)
        elif status_code >= 400:
            logger.warning("REQUEST %s %s → %d [%.3fs]", method, path, status_code, duration)
        else:
            logger.info("REQUEST %s %s → %d [%.3fs]", method, path, status_code, duration)


class SecurityHeadersASGIMiddleware:
    """Pure ASGI security-headers injection via a send wrapper."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        headers = security_headers.get_security_headers()

        async def send_wrapper(message: Message) -> None:
            if message["type"] == "http.response.start":
                raw = list(message.get("headers", []))
                for header, value in headers.items():
                    raw.append((header.encode(), value.encode()))
                message = dict(message, headers=raw)
            await send(message)

        await self.app(scope, receive, send_wrapper)


def register_middleware(app: Any) -> None:
    app.add_middleware(ObservabilityASGIMiddleware)
    app.add_middleware(SecurityHeadersASGIMiddleware)
