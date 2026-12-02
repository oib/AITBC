"""#3239 pins: /health and /ready bypass the blocking handler pool.

Every exchange route used to funnel through ``_dispatch`` →
``_HANDLER_POOL`` (8 threads shared with handlers that can block ~10s per
Coingecko/RPC call), so a few concurrent price.json requests stalled the
probes with them. The probes are now native FastAPI routes registered
before the catch-all, and /exchange/price.json gained edge rate-limit +
cache in the nginx example.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from apps.exchange.simple_exchange.main import app

_REPO_ROOT = Path(__file__).resolve().parents[3]
_NGINX_EXAMPLE = _REPO_ROOT / "examples" / "nginx" / "nginx-aitbc.conf.example"


def _route_paths() -> list[str]:
    return [getattr(r, "path", "") for r in app.routes]


def test_probe_routes_registered_before_catch_all():
    """The literal probe paths must match before /{full_path:path} — route
    order is what keeps them out of the handler pool."""
    paths = _route_paths()
    catch_all = paths.index("/{full_path:path}")
    for probe in ("/health", "/api/health", "/ready", "/api/ready"):
        assert paths.index(probe) < catch_all, f"{probe} must precede the catch-all"


def test_health_answers_without_dispatch(monkeypatch):
    """If /health ever routes through _dispatch again this fails loudly."""
    import apps.exchange.simple_exchange.main as main_mod

    def _boom(*_a, **_k):  # pragma: no cover - must never run
        raise AssertionError("/health must not enter the handler pool")

    monkeypatch.setattr(main_mod, "_dispatch", _boom)
    client = TestClient(app)
    for path in ("/health", "/api/health"):
        resp = client.get(path)
        assert resp.status_code == 200
        assert resp.json()["status"] == "ok"
        assert resp.headers.get("access-control-allow-origin") == "*"


def test_ready_answers_without_dispatch(monkeypatch, exchange_db):
    """Same bypass proof for /ready — it must answer even when every pool
    worker would be busy."""
    import apps.exchange.simple_exchange.main as main_mod

    def _boom(*_a, **_k):  # pragma: no cover - must never run
        raise AssertionError("/ready must not enter the handler pool")

    monkeypatch.setattr(main_mod, "_dispatch", _boom)

    client = TestClient(app)
    for path in ("/ready", "/api/ready"):
        resp = client.get(path)
        assert resp.status_code == 200
        body = resp.json()
        assert body["status"] == "ready"
        assert body["checks"] == ["database"]


def test_ready_still_reports_not_ready(exchange_db, monkeypatch, tmp_path):
    """The pool-independent route keeps the 503 semantics of ready_check."""
    # A regular file where the DB directory would need to be: unopenable for
    # EVERY user, including root. (A literal "/nonexistent-dir" is not —
    # get_db_path() makedirs it, and tests running as root, e.g. on node2,
    # could create it, which is what made this pin host-dependent.)
    blocker = tmp_path / "db-dir-blocker"
    blocker.write_text("not a directory")
    monkeypatch.setenv("EXCHANGE_DATABASE_URL", f"sqlite:///{blocker}/exchange.db")

    resp = TestClient(app).get("/ready")
    assert resp.status_code == 503
    body = resp.json()
    assert body["status"] == "not_ready"
    assert body["failed"] == ["database"]
    # probe stays unauthenticated-safe: no exception text leaks
    assert "unable to open" not in resp.text


def _price_json_block() -> str:
    if not _NGINX_EXAMPLE.exists():
        # Filtered/export trees exclude examples/ — the pin cannot assert
        # content that is not in the tree (#3808).
        pytest.skip(f"{_NGINX_EXAMPLE} not present in this tree")
    conf = _NGINX_EXAMPLE.read_text()
    marker = "location /exchange/price.json {"
    start = conf.index(marker)
    end = conf.index("\n    }", start)
    return conf[start:end]


def test_price_json_location_is_rate_limited_and_cached():
    """The public price.json location must draw from the exchange_api zone
    and the shared exchange_api_cache — same protection as /exchange-api/*."""
    block = _price_json_block()
    assert "limit_req zone=exchange_api" in block
    assert "limit_req_status 429" in block
    assert "proxy_cache exchange_api_cache;" in block
    assert "proxy_cache_valid 200" in block
    assert "proxy_cache_use_stale" in block


def test_price_json_cache_key_has_no_credentials():
    block = _price_json_block()
    assert "proxy_cache_key $scheme$host$uri" in block
    assert "proxy_hide_header Set-Cookie" in block
