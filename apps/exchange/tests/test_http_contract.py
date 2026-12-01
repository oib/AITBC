"""Characterisation tests for the simple_exchange HTTP surface (APP-54).

APP-54 is the migration of this service from stdlib http.server to FastAPI. These
tests pin the wire contract — routes, auth, CORS, malformed bodies — so a
behavioural change is visible rather than assumed.

These tests describe what the service does today, at the wire level: which paths exist on
which methods, which require X-Api-Key, what CORS headers come back, and how malformed
requests are answered. They are deliberately about status codes and headers rather than
response bodies -- bodies depend on blockchain RPC and database contents, whereas the
routing table and the auth boundary are what a rewrite must not change quietly.

Run against the real handler through a real socket, because that is the thing being
replaced. When the FastAPI version lands, this file should pass against it unchanged; any
line that has to be edited is a behavioural change that someone chose.
"""

from __future__ import annotations

import json
import os
import socket
import sys
import threading
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import pytest

_REPO_ROOT = str(Path(__file__).resolve().parents[3])
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

API_KEY = "characterisation-test-key"


@pytest.fixture(scope="module")
def server(tmp_path_factory):
    """The real ExchangeAPIHandler on a real socket, against a temporary database."""
    db_dir = tmp_path_factory.mktemp("exchange-db")
    os.environ["EXCHANGE_DATABASE_URL"] = f"sqlite:///{db_dir}/exchange.db"
    os.environ["EXCHANGE_API_KEY"] = API_KEY
    # This file characterises the PRE-phase-2 contract (X-Api-Key write guard,
    # free-text user_address). ETH-11 phase 2 made signed envelopes the
    # default auth for /api/orders; the phase-2 surface gets its own contract
    # module (test_signed_orders_contract.py).
    os.environ["EXCHANGE_REQUIRE_SIGNED_ORDERS"] = "0"
    # Point the RPC base at a port nothing is listening on: the routes that reach for the
    # chain should fail as "upstream unavailable", not hang or contact a real node.
    os.environ["BLOCKCHAIN_RPC_BASE_URL"] = "http://127.0.0.1:1"

    # handlers/base.py binds RPC_BASE_URL at import time. If an earlier test module
    # already imported the exchange package, the env var above would be ignored and
    # the app would keep talking to whatever the environment had then (e.g. a live
    # :8202 on nodes that run one). Drop the package from sys.modules so the imports
    # below re-bind every module-level constant against the env vars just set.
    pkg = "apps.exchange.simple_exchange"
    for name in [m for m in sys.modules if m == pkg or m.startswith(pkg + ".")]:
        sys.modules.pop(name)

    from apps.exchange.simple_exchange.db import init_db
    from apps.exchange.simple_exchange.main import app

    init_db()

    import uvicorn

    config = uvicorn.Config(app, host="127.0.0.1", port=0, log_level="error")
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    for _ in range(100):
        if server.started:
            break
        thread.join(0.05)
    else:
        raise RuntimeError("uvicorn did not start")
    port = server.servers[0].sockets[0].getsockname()[1]
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        thread.join(timeout=5)


def raw_request_status(base: str, request_line: str) -> int:
    """Send a request line verbatim and return its status code.

    Needed for targets urllib will not construct, such as one starting with "..".
    """
    port = int(base.rsplit(":", 1)[1])
    sock = socket.create_connection(("127.0.0.1", port), timeout=15)
    try:
        sock.sendall(f"{request_line}\r\nHost: 127.0.0.1\r\nConnection: close\r\n\r\n".encode())
        data = b""
        while True:
            chunk = sock.recv(4096)
            if not chunk:
                break
            data += chunk
    finally:
        sock.close()
    return int(data.decode(errors="replace").split()[1])


def request(base: str, method: str, path: str, *, body=None, api_key: str | None = None):
    """Issue a request and return (status, headers, body-text) without raising."""
    data = None
    headers = {}
    if body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    if api_key is not None:
        headers["X-Api-Key"] = api_key

    req = Request(f"{base}{path}", data=data, headers=headers, method=method)
    try:
        with urlopen(req, timeout=15) as response:
            return (
                response.status,
                {k.lower(): v for k, v in dict(response.headers).items()},
                response.read().decode(),
            )
    except HTTPError as e:
        return e.code, {k.lower(): v for k, v in dict(e.headers).items()}, e.read().decode()


# Every route the dispatcher in handlers/__init__.py knows about, and whether it is behind
# the X-Api-Key check. Written out rather than derived, so a route silently disappearing
# during the migration shows up as a failure here.
GET_ROUTES_PUBLIC = [
    "/health",
    "/api/health",
    "/api/trades/recent",
    "/api/orders/orderbook",
    "/metrics",
    "/v1/exchange/history",
    "/exchange/price.json",
]

# Reads that do require X-Api-Key. Grouped separately because "which reads are public" is
# the kind of thing a rewrite gets wrong quietly. None remain — the wallet-balance,
# total-supply and treasury-balance reads were removed in #3234.
GET_ROUTES_AUTHED: list[str] = []

# Routes taking an id. A nonexistent id answers 404, so they cannot be checked by "is it
# routed"; they are listed to record that the id-bearing form exists at all.
GET_ROUTES_WITH_ID: list[str] = []

POST_ROUTES_AUTHED = [
    "/api/orders",
    "/v1/exchange/orders",
]

# Retired in #3234: the bridge, marketplace, treasury and wallet-balance/connect
# handlers were dead code — nothing routed to them (nginx sends /v1/market/ to
# the marketplace service and /v1/bridge/ to the wallet service) and several
# answered with fabricated or always-pending data. They must stay 404.
RETIRED_ROUTES = [
    ("GET", "/v1/market/offers"),
    ("GET", "/v1/market/orders"),
    ("GET", "/v1/market/offers/some-id"),
    ("GET", "/v1/bridge/price"),
    ("GET", "/v1/bridge/status"),
    ("GET", "/v1/bridge/deposits"),
    ("GET", "/v1/bridge/deposit/some-id"),
    ("GET", "/v1/cross-chain/rates"),
    ("GET", "/api/wallet/balance"),
    ("GET", "/api/total-supply"),
    ("GET", "/api/treasury-balance"),
    ("POST", "/v1/market/offers"),
    ("POST", "/v1/market/offers/some-id/book"),
    ("POST", "/v1/bridge/deposit"),
    ("POST", "/v1/bridge/withdraw"),
    ("POST", "/v1/bridge/estimate"),
    ("POST", "/api/wallet/connect"),
    ("DELETE", "/v1/market/offers/some-id"),
    ("DELETE", "/v1/market/orders/some-id"),
]


class TestRoutingTable:
    @pytest.mark.parametrize("path", GET_ROUTES_PUBLIC)
    def test_get_route_exists(self, server, path):
        """Every declared GET route is dispatched."""
        status, _, _ = request(server, "GET", path)
        assert status != 404, f"GET {path} is no longer routed"

    @pytest.mark.parametrize("path", GET_ROUTES_AUTHED)
    def test_authed_get_route_exists(self, server, path):
        """Routed but behind the key: a missing key gives 401, not 404."""
        status, _, _ = request(server, "GET", path)
        assert status == 401, f"GET {path} answered {status}, expected the auth check"

    @pytest.mark.parametrize("path", GET_ROUTES_WITH_ID)
    def test_id_route_answers_404_for_an_unknown_id(self, server, path):
        status, _, _ = request(server, "GET", path)
        assert status == 404

    def test_unknown_get_is_404(self, server):
        status, _, _ = request(server, "GET", "/no/such/route")
        assert status == 404

    def test_unknown_post_is_404(self, server):
        status, _, _ = request(server, "POST", "/no/such/route", body={})
        assert status == 404

    def test_unknown_delete_is_404(self, server):
        status, _, _ = request(server, "DELETE", "/no/such/route")
        assert status == 404

    def test_health_is_json_and_ok(self, server):
        status, headers, body = request(server, "GET", "/health")
        assert status == 200
        assert headers.get("content-type") == "application/json"
        json.loads(body)

    @pytest.mark.parametrize("method,path", RETIRED_ROUTES)
    def test_retired_route_is_404(self, server, method, path):
        """#3234: the dead bridge/market/treasury/wallet surface stays removed."""
        status, _, _ = request(server, method, path, body={})
        assert status == 404, f"{method} {path} answered {status}, expected 404"


class TestAuthBoundary:
    """Which endpoints require X-Api-Key is the security-relevant half of this surface."""

    @pytest.mark.parametrize("path", POST_ROUTES_AUTHED)
    def test_write_route_rejects_a_missing_key(self, server, path):
        status, _, _ = request(server, "POST", path, body={})
        assert status == 401, f"POST {path} accepted a request with no API key"

    @pytest.mark.parametrize("path", POST_ROUTES_AUTHED)
    def test_write_route_rejects_a_wrong_key(self, server, path):
        status, _, _ = request(server, "POST", path, body={}, api_key="not-the-key")
        assert status == 401, f"POST {path} accepted a wrong API key"

    @pytest.mark.parametrize("path", GET_ROUTES_PUBLIC)
    def test_read_routes_do_not_require_a_key(self, server, path):
        """Reads are public today. If the migration changes that, it should be on purpose."""
        status, _, _ = request(server, "GET", path)
        assert status != 401, f"GET {path} now demands an API key"

    @pytest.mark.parametrize("path", GET_ROUTES_AUTHED)
    def test_authed_read_rejects_a_wrong_key(self, server, path):
        status, _, _ = request(server, "GET", path, api_key="not-the-key")
        assert status == 401

    def test_a_valid_key_gets_past_the_auth_check(self, server):
        """Not 401 -- what happens after auth depends on the body and is not pinned here."""
        status, _, _ = request(server, "POST", "/api/orders", body={}, api_key=API_KEY)
        assert status != 401


class TestCORS:
    def test_options_preflight(self, server):
        status, headers, _ = request(server, "OPTIONS", "/health")
        assert status == 200
        assert headers.get("access-control-allow-origin") == "*"
        assert "GET" in headers.get("access-control-allow-methods", "")
        assert "POST" in headers.get("access-control-allow-methods", "")

    def test_responses_carry_the_cors_origin_header(self, server):
        _, headers, _ = request(server, "GET", "/health")
        assert headers.get("access-control-allow-origin") == "*"


class TestMalformedRequests:
    def test_invalid_json_body_is_400(self, server):
        req = Request(
            f"{server}/api/orders",
            data=b"{not json",
            headers={"Content-Type": "application/json", "X-Api-Key": API_KEY},
            method="POST",
        )
        try:
            with urlopen(req, timeout=15) as response:
                status = response.status
        except HTTPError as e:
            status = e.code
        assert status == 400

    def test_oversized_body_is_413(self, server):
        # MAX_BODY_BYTES is 2 MB in handlers/base.py.
        payload = b'{"padding": "' + b"x" * (2 * 1024 * 1024 + 100) + b'"}'
        req = Request(
            f"{server}/api/orders",
            data=payload,
            headers={"Content-Type": "application/json", "X-Api-Key": API_KEY},
            method="POST",
        )
        try:
            with urlopen(req, timeout=30) as response:
                status = response.status
        except HTTPError as e:
            status = e.code
        assert status == 413

    def test_dot_dot_path_is_rejected(self, server):
        """do_GET refuses a path starting with .. before routing.

        Sent over a raw socket: urllib cannot express a request target that does not begin
        with "/" -- it reads the leading ".." as part of the host.
        """
        assert raw_request_status(server, "GET ../secrets HTTP/1.1") == 400

    def test_double_slash_path_is_normalised_not_rejected(self, server):
        """Recorded because it is not what the guard in do_GET looks like it does.

        That guard also tests for a leading "//", but the path is already normalised by the
        time it runs -- "//health" is served as "/health" (200) and "//evil" falls through
        to the ordinary 404, so the "//" arm is dead code. Normalising is the safe outcome,
        so this records the behaviour rather than calling it a bug; a FastAPI rewrite should
        be checked against it deliberately.
        """
        status, _, _ = request(server, "GET", "//evil")
        assert status == 404

        status, _, _ = request(server, "GET", "//health")
        assert status == 200


class TestVersionedExchangeAliases:
    """AUDIT-APIVER-1 (#1573): the signed-order mutating routes are also served
    under /v1/exchange/* — same dispatch, same auth, same status codes as the
    deprecated /api/* spellings. /api/internal/* stays unversioned by design."""

    ALIASES = [
        ("/api/orders", "/v1/exchange/orders"),
        ("/api/orders/7/cancel", "/v1/exchange/orders/7/cancel"),
        ("/api/exchange/nodes/register", "/v1/exchange/nodes/register"),
        ("/api/exchange/nodes/payout", "/v1/exchange/nodes/payout"),
    ]

    @pytest.mark.parametrize("legacy,versioned", ALIASES)
    def test_alias_answers_identically_to_legacy(self, server, legacy, versioned):
        """No key and valid key: the versioned spelling must dispatch to the
        same handler and produce the same status as the legacy one (a 404 on
        cancel is the handler's order-not-found, not a missing route)."""
        for api_key in (None, API_KEY):
            legacy_status, _, _ = request(server, "POST", legacy, body={}, api_key=api_key)
            versioned_status, _, _ = request(server, "POST", versioned, body={}, api_key=api_key)
            assert versioned_status == legacy_status, (
                f"{versioned} (key={api_key is not None}) -> {versioned_status} != {legacy} -> {legacy_status}"
            )

    @pytest.mark.parametrize("path", ["/v1/exchange/orders"])
    def test_versioned_write_route_is_routed_and_authed(self, server, path):
        """A routed write route answers 401 without a key — 404 would mean the
        alias never reached the dispatcher. (register/payout legitimately 404
        here: their feature flags are off in this fixture, on both spellings.)"""
        status, _, _ = request(server, "POST", path, body={})
        assert status == 401, f"POST {path} answered {status}, expected the auth check"

    def test_unversioned_internal_and_wallet_routes_have_no_alias(self, server):
        for path in ("/v1/exchange/internal/exchange-settlement", "/v1/exchange/wallet/connect"):
            status, _, _ = request(server, "POST", path, body={}, api_key=API_KEY)
            assert status == 404, f"POST {path} must stay unrouted"
