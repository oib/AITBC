"""
Prometheus metrics middleware for HTTP request/response instrumentation.

Tracks:
- Request latency histograms by method and endpoint
- Total request counter by method, endpoint, and status
- Error rate counter (4xx and 5xx responses)
"""

import time

from fastapi import Request
from prometheus_client import Counter, Histogram
from starlette.types import ASGIApp, Message, Receive, Scope, Send

# Default registry metrics (not using custom registry to avoid conflicts)
REQUEST_LATENCY = Histogram(
    "http_request_duration_seconds",
    "HTTP request latency in seconds",
    ["method", "endpoint", "status_code"],
    buckets=[0.001, 0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0],
)

REQUEST_COUNT = Counter(
    "http_requests_total",
    "Total HTTP requests",
    ["method", "endpoint", "status_code"],
)

ERROR_COUNT = Counter(
    "http_errors_total",
    "Total HTTP errors (4xx and 5xx)",
    ["method", "endpoint", "status_code"],
)


class PrometheusMetricsMiddleware:
    """Middleware to collect Prometheus metrics for all HTTP requests.

    Pure ASGI rather than ``BaseHTTPMiddleware``: the base class spawns an
    anyio task and copies contextvars on every request.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        request = Request(scope)
        start_time = time.perf_counter()
        status = 500

        async def send_wrapper(message: Message) -> None:
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
            await send(message)

        try:
            await self.app(scope, receive, send_wrapper)
        finally:
            duration = time.perf_counter() - start_time

            method = request.method
            # Label by the matched route *template*, never the raw path:
            # /v1/jobs/<id> style URLs made every distinct id a new series
            # and any unauthenticated 404 URL grew the cardinality without
            # bound (#3089). FastAPI puts the APIRoute in scope["route"];
            # scope["state"].route_path remains honoured for apps that set
            # it themselves. Anything unrouted collapses to "unmatched".
            endpoint = "unmatched"
            if hasattr(request.state, "route_path"):
                endpoint = request.state.route_path
            else:
                route = scope.get("route")
                route_path = getattr(route, "path", None) or getattr(route, "path_format", None)
                if route_path:
                    endpoint = route_path
            status_code = str(status)

            REQUEST_COUNT.labels(
                method=method,
                endpoint=endpoint,
                status_code=status_code,
            ).inc()

            REQUEST_LATENCY.labels(
                method=method,
                endpoint=endpoint,
                status_code=status_code,
            ).observe(duration)

            # Track errors (4xx and 5xx)
            if status >= 400:
                ERROR_COUNT.labels(
                    method=method,
                    endpoint=endpoint,
                    status_code=status_code,
                ).inc()
