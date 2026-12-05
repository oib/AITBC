"""#3122: wildcard CORS must not extend to cross-origin writes.

``CORS_ORIGINS=*`` makes CORSMiddleware answer every origin with
``Access-Control-Allow-Origin: *``. Reads under that policy are fine; the
risk is a hostile site driving visitors' browsers to POST mutations
(/rpc/join key mints, /rpc/transaction) and read the responses. The
``WildcardWriteCORSGate`` middleware strips the wildcard ACAO on unsafe
methods and on preflights that request an unsafe method, while leaving
reads and explicit-origin allowlists untouched.
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from aitbc_chain.app import WildcardWriteCORSGate

ORIGIN = {"Origin": "https://evil.example"}


def _app_with_acao() -> object:
    """Minimal ASGI app that answers every request with ACAO:*."""
    # ASGI triple

    async def app(scope, receive, send):  # noqa: ANN001, ANN202
        await send(
            {
                "type": "http.response.start",
                "status": 200,
                "headers": [(b"access-control-allow-origin", b"*")],
            }
        )
        await send({"type": "http.response.body", "body": b"{}"})

    return app


def _client() -> TestClient:
    return TestClient(WildcardWriteCORSGate(_app_with_acao()))  # type: ignore[arg-type]


def test_get_keeps_wildcard_acao() -> None:
    resp = _client().get("/rpc/anything", headers=ORIGIN)
    assert resp.headers["access-control-allow-origin"] == "*"


def test_head_keeps_wildcard_acao() -> None:
    resp = _client().head("/rpc/anything", headers=ORIGIN)
    assert resp.headers["access-control-allow-origin"] == "*"


def test_post_loses_wildcard_acao() -> None:
    resp = _client().post("/rpc/join", json={}, headers=ORIGIN)
    assert resp.headers.get("access-control-allow-origin") != "*"


def test_preflight_for_post_loses_wildcard_acao() -> None:
    resp = _client().options(
        "/rpc/join",
        headers={**ORIGIN, "Access-Control-Request-Method": "POST"},
    )
    assert resp.headers.get("access-control-allow-origin") != "*"


def test_preflight_for_get_keeps_wildcard_acao() -> None:
    resp = _client().options(
        "/rpc/blocks",
        headers={**ORIGIN, "Access-Control-Request-Method": "GET"},
    )
    assert resp.headers["access-control-allow-origin"] == "*"


def test_non_wildcard_acao_is_never_stripped() -> None:
    """An explicit origin allowlist answer must pass through untouched."""

    async def app(scope, receive, send):  # noqa: ANN001, ANN202
        await send(
            {
                "type": "http.response.start",
                "status": 200,
                "headers": [(b"access-control-allow-origin", b"https://app.aitbc.example")],
            }
        )
        await send({"type": "http.response.body", "body": b"{}"})

    client = TestClient(WildcardWriteCORSGate(app))  # type: ignore[arg-type]
    resp = client.post("/rpc/join", json={}, headers=ORIGIN)
    assert resp.headers["access-control-allow-origin"] == "https://app.aitbc.example"


def test_gate_is_wired_into_create_app(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    """The gate must be installed on the real app, not just exist as a class."""
    from aitbc_chain.app import create_app
    from aitbc_chain.config import settings

    monkeypatch.setenv("PEER_KEYS_DB", str(tmp_path / "peer_keys.db"))
    monkeypatch.setenv("AITBC_ENABLE_RATE_LIMITING", "false")
    monkeypatch.setattr(settings, "cors_origins", ["*"])

    with TestClient(create_app()) as client:
        read = client.get("/health", headers=ORIGIN)
        assert read.headers.get("access-control-allow-origin") == "*"
        write = client.post("/rpc/join", json={"node_id": "bad node!"}, headers=ORIGIN)
        assert write.headers.get("access-control-allow-origin") != "*"
