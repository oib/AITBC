"""#3428 pins: non-ASCII credentials must 401, never 500.

``hmac.compare_digest(str, str)`` raises ``TypeError`` unless both sides are
ASCII. A Bearer token, ``X-Api-Key`` or login password containing any
non-ASCII character therefore turned ``shared_key_principal`` (and the demo
login comparator) into a 500 on every principal-resolving route — any client
could produce 5xx on public routes at will. Pins: the shared resolver, the
login comparator and the follower-key gate all degrade to "no match" instead
of raising, and the HTTP surfaces answer 401.
"""

from __future__ import annotations

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from agent_app.routers import auth as auth_router
from agent_app.routers import coin_requests as coin_requests_router
from agent_app.services import agent_auth


class TestSharedKeyPrincipal:
    def test_non_ascii_token_returns_none_not_raise(self, monkeypatch):
        monkeypatch.setenv("COORDINATOR_API_KEY", "s3cr3t-key")
        assert agent_auth.shared_key_principal("pässwörd") is None
        assert agent_auth.shared_key_principal("s3cr3t-key") is not None
        assert agent_auth.shared_key_principal("wrong") is None

    def test_non_ascii_expected_still_safe(self, monkeypatch):
        # Even a non-ASCII configured key must not raise on the compare.
        monkeypatch.setenv("COORDINATOR_API_KEY", "klíč-🔑")
        assert agent_auth.shared_key_principal("anything") is None

    def test_const_time_text_eq_never_raises(self):
        assert agent_auth.const_time_text_eq("abc", "abc") is True
        assert agent_auth.const_time_text_eq("abc", "abd") is False
        assert agent_auth.const_time_text_eq("café", "café") is True
        assert agent_auth.const_time_text_eq("café", "cafe") is False
        # Lone surrogates (reachable via JSON "\ud800") must not raise either.
        assert agent_auth.const_time_text_eq("\ud800", "x") is False


class TestNonAsciiBearerHTTP:
    """Non-ASCII credentials on the wire are latin-1-decoded header text —
    httpx refuses to *send* them, so drive resolve_request_principal with a
    crafted ASGI scope exactly as a real request would arrive."""

    @staticmethod
    def _request(headers: list[tuple[bytes, bytes]]):
        from starlette.requests import Request

        return Request(
            {
                "type": "http",
                "method": "POST",
                "path": "/",
                "query_string": b"",
                "headers": headers,
            }
        )

    async def test_non_ascii_bearer_resolves_none(self):
        req = self._request([(b"authorization", "Bearer café".encode("latin-1"))])
        assert await agent_auth.resolve_request_principal(req) is None

    async def test_non_ascii_x_api_key_resolves_none(self):
        req = self._request([(b"x-api-key", "café".encode("latin-1"))])
        assert await agent_auth.resolve_request_principal(req) is None


class TestLoginAndFollowerKey:
    @pytest.fixture
    def bare_client(self, monkeypatch):
        monkeypatch.setenv("ADMIN_PASSWORD", "admin-pw")
        monkeypatch.setenv("OPERATOR_PASSWORD", "op-pw")
        monkeypatch.setenv("USER_PASSWORD", "user-pw")
        monkeypatch.setenv("FOLLOWER_API_KEY", "follower-pw")
        app = FastAPI()
        app.include_router(auth_router.router)
        app.include_router(coin_requests_router.router)
        return TestClient(app)

    def test_login_non_ascii_password_401(self, bare_client):
        resp = bare_client.post(
            "/api/v1/auth/login",
            json={"username": "admin", "password": "pässwörd"},
        )
        assert resp.status_code == 401, resp.text

    def test_login_ascii_wrong_password_still_401(self, bare_client):
        resp = bare_client.post(
            "/api/v1/auth/login",
            json={"username": "admin", "password": "wrong"},
        )
        assert resp.status_code == 401, resp.text

    def test_follower_key_non_ascii_401(self, bare_client, monkeypatch):
        # httpx refuses non-ASCII header values, so exercise the gate
        # directly — it is the function the route delegates to.
        from fastapi import HTTPException

        with pytest.raises(HTTPException) as exc:
            coin_requests_router._require_api_key("café")
        assert exc.value.status_code == 401
        # ASCII paths unchanged: wrong key 401s, the configured key passes.
        with pytest.raises(HTTPException) as exc:
            coin_requests_router._require_api_key("wrong")
        assert exc.value.status_code == 401
        coin_requests_router._require_api_key("follower-pw")  # no raise
