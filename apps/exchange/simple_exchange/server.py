#!/usr/bin/env python3
"""CLI entry point for the AITBC Trade Exchange FastAPI service."""

import argparse

import uvicorn

from aitbc.aitbc_logging import configure_logging, get_logger

configure_logging(level="INFO", service_name="exchange", to_file=True)
logger = get_logger(__name__)


def main():
    parser = argparse.ArgumentParser(description="AITBC Exchange API Server")
    parser.add_argument("--port", type=int, default=8106, help="Port to run the server on")
    # #3238: loopback by default — the systemd unit binds via EXCHANGE_HOST,
    # and a bare manual run must not expose the exchange on every interface.
    parser.add_argument("--host", type=str, default="127.0.0.1", help="Host to bind the server to")
    args = parser.parse_args()

    logger.info("Starting AITBC Exchange API Server on %s:%s", args.host, args.port)
    # Imported here so --help is fast; app triggers DB init via lifespan.
    from .main import app

    # ETH-19B: keep scope["client"] as the wire peer. uvicorn's default
    # ProxyHeadersMiddleware rewrites it from X-Forwarded-For whenever the
    # immediate peer is trusted (default 127.0.0.1, widened by
    # FORWARDED_ALLOW_IPS) — spoofable input for the internal settlement
    # endpoint's loopback gate. Nothing else consumes request.client: the
    # rate limiter prefers nginx's X-Real-IP under its own
    # EXCHANGE_TRUSTED_PROXIES check, so the rewrite bought nothing.
    uvicorn.run(
        app, host=args.host, port=args.port, log_level="critical", access_log=False, proxy_headers=False, log_config=None
    )


if __name__ == "__main__":
    main()
