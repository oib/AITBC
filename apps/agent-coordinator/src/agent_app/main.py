import argparse
import os
from ipaddress import ip_address

import uvicorn
from fastapi import FastAPI
from fastapi.middleware.trustedhost import TrustedHostMiddleware
from aitbc.middleware import RequestValidationMiddleware, setup_cors

from aitbc.aitbc_logging import configure_logging, get_logger
from aitbc.rate_limiting import RateLimitMiddleware, client_ip_for_rate_limit

from .config import settings, validated_cors_origins
from .exceptions import register_exception_handlers
from .lifespan import lifespan
from .middleware import register_middleware
from .routers import ROUTERS
from .routers.health import router as health_router
from .version import service_version

configure_logging(level="INFO", service_name="agent-coordinator", to_file=True)
logger = get_logger(__name__)


def create_app() -> FastAPI:
    # #5359: the published openapi.json is the integration contract for
    # external agents, but it carried no servers entry — consumers joining
    # paths onto the host root built URLs that 404 (awstats showed exactly
    # this failure pattern). Both path families in the spec (/v1/* and
    # /api/v1/agent/*) forward verbatim through the api-gateway's v2
    # service-qualified surface, so the single correct public base is the
    # relative /api/v2/agent-coordinator — relative so the spec is
    # truthful on whatever host serves it.
    app = FastAPI(
        title="AITBC Agent Coordinator",
        description="Advanced multi-agent coordination and management system",
        version=service_version(),
        lifespan=lifespan,
        servers=[
            {
                "url": os.getenv(
                    "AGENT_OPENAPI_SERVER_URL",
                    "/api/v2/agent-coordinator",
                )
            }
        ],
    )

    setup_cors(app, allow_origins=validated_cors_origins(settings.cors_origins_list))

    # #3078: ALLOWED_HOSTS was parsed from env but never consumed — every
    # Host header was accepted regardless of the setting. Wire it so the
    # knob is real; the "*" default preserves accept-all behavior.
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=settings.allowed_hosts_list)

    # Cap request bodies at the edge of the app: this service binds :8107
    # directly and the api-gateway's 10MB cap only covers proxied paths —
    # without this middleware every pydantic body and `await request.body()`
    # was unbounded (DOS-AUDIT-1 / #1547). 5MB matches the nginx
    # client_max_body_size on the proxied /agent/* locations.
    app.add_middleware(RequestValidationMiddleware, max_request_size=5 * 1024 * 1024)

    # Add rate limiting middleware — scoped to mutating methods so GET
    # polling (dashboards, status pages, agent status reads) is never
    # throttled into a self-DoS, matching trading/pool-hub. Keyed by
    # client_ip_for_rate_limit (trusted-proxy aware) rather than the raw
    # peer default, which collapses proxied callers into one bucket.
    _MUTATING_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})
    app.add_middleware(
        RateLimitMiddleware,
        rate=100,
        per=60,
        key_func=client_ip_for_rate_limit,
        methods=_MUTATING_METHODS,
        exclude_paths=["/health", "/metrics", "/v1/metrics"],
        error_message="Agent coordinator rate limit exceeded",
    )

    for router in ROUTERS:
        # Check if router already has a prefix (like agent_messaging.router)
        if hasattr(router, "prefix") and router.prefix.startswith("/api"):
            app.include_router(router)
        else:
            app.include_router(router, prefix="/v1")

    # Add health router without prefix for direct access to /health
    app.include_router(health_router)

    register_middleware(app)
    register_exception_handlers(app)
    return app


app = create_app()


# SECRET-RELOAD-1 (#1776): reload JWT/API-key secrets from env files on SIGHUP.
try:
    from aitbc.auth import install_auth_reload_signal as _install_auth_reload_signal
except ImportError:  # aitbc.auth unavailable in minimal test envs
    _install_auth_reload_signal = None  # type: ignore[assignment]
if _install_auth_reload_signal is not None:
    _install_auth_reload_signal()


def _is_loopback(host: str) -> bool:
    try:
        return ip_address(host).is_loopback
    except ValueError:
        return False


def main(*, bind_host: str | None = None, allow_non_loopback: bool = False) -> None:
    host = settings.host if bind_host is None else bind_host
    if not allow_non_loopback and not _is_loopback(host):
        raise SystemExit("Non-loopback binds require --allow-non-loopback")
    # #3467: pass the already-built app object so uvicorn does not re-import
    # ``agent_app.main`` — the import-string form ran ``create_app()``,
    # ``configure_logging()`` and the SIGHUP install a second time and leaked
    # the first file log handler. ``reload`` still needs the import string.
    reload_enabled = os.getenv("UVICORN_RELOAD", "false").lower() in ("true", "1", "yes")
    uvicorn.run(
        "agent_app.main:app" if reload_enabled else app,
        host=host,
        port=settings.port,
        reload=reload_enabled,
        log_level="warning",
        access_log=False,
        log_config=None,
        # MEM-WS-BOUNDS-1 (#3903): cap websocket message size — uvicorn's
        # 16MiB default lets one peer buffer huge frames per connection.
        ws_max_size=1024 * 1024,
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--bind-host")
    parser.add_argument("--allow-non-loopback", action="store_true")
    args = parser.parse_args()
    main(bind_host=args.bind_host, allow_non_loopback=args.allow_non_loopback)
