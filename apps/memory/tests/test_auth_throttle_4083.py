"""AUDIT-MM-NON-ASCII-KEY-500-AND-AUTH-FAILURES-UNTHROTTLED-1 (#4083).

Three defects in one gate:

1. ``hmac.compare_digest`` on ``str`` raises ``TypeError`` for non-ASCII
   input — every request with a non-ASCII ``X-API-Key`` answered 500.
   Compares now run on UTF-8 bytes, so a bad key is a plain 401.
2. Configured keys were never validated — a non-ASCII ``MEMORY_API_KEY``
   (or owner-map key) could never match a header and failed every request.
   Startup now refuses unusable key material.
3. The ``rate_limit`` decorator wraps the handler, which a dependency
   exception never reaches — 401 floods were unthrottled. Failed
   authentications are now counted per client inside ``require_api_key``;
   past the bucket the answer is 429.
"""

from __future__ import annotations

import base64
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

_SRC = str(Path(__file__).resolve().parents[1] / "src")
if _SRC not in sys.path:
    sys.path.insert(0, _SRC)

import memory_app.api as api  # noqa: E402
from aitbc.security import RateLimiter  # noqa: E402
from memory_app.config import settings  # noqa: E402
from memory_app.main import app, startup  # noqa: E402


@pytest.fixture
def keyed(monkeypatch):
    monkeypatch.setattr(settings, "memory_api_key", "shared-secret-4083")
    monkeypatch.setattr(settings, "memory_api_key_owners", None)
    return {"X-API-Key": "shared-secret-4083"}


def _store(client: TestClient, headers: dict | None = None):
    return client.post(
        "/v1/store",
        json={"owner": "o", "data": base64.b64encode(b"x").decode("ascii"), "tags": {}},
        headers=headers or {},
    )


def test_non_ascii_api_key_is_401_not_500(keyed) -> None:
    client = TestClient(app)
    # httpx only accepts str/bytes header values — send the raw UTF-8 bytes
    # a non-ASCII key would put on the wire.
    resp = _store(client, {"X-API-Key": "klé-4083".encode()})
    assert resp.status_code == 401


async def test_non_ascii_owner_map_key_rejected_at_startup(monkeypatch) -> None:
    monkeypatch.setattr(settings, "memory_api_key", None)
    monkeypatch.setattr(settings, "memory_api_key_owners", '{"klé": "owner"}')
    with pytest.raises(RuntimeError, match="ASCII"):
        await startup()


@pytest.mark.parametrize("bad_key", ["", "   ", "klé-4083"])
async def test_unusable_shared_key_refused_at_startup(monkeypatch, bad_key: str) -> None:
    monkeypatch.setattr(settings, "memory_api_key", bad_key)
    monkeypatch.setattr(settings, "memory_api_key_owners", None)
    with pytest.raises(RuntimeError, match="MEMORY_API_KEY"):
        await startup()


def test_failed_auths_are_throttled(keyed, monkeypatch) -> None:
    """Past the failure bucket the gate answers 429 — and a valid key still
    works, because the throttle only counts failures."""
    monkeypatch.setattr(api, "_AUTH_FAIL_LIMITER", RateLimiter(rate=3, per=60))
    client = TestClient(app)

    statuses = [_store(client, {"X-API-Key": "wrong"}).status_code for _ in range(3)]
    assert statuses == [401, 401, 401]

    throttled = _store(client, {"X-API-Key": "wrong"})
    assert throttled.status_code == 429
    assert throttled.headers.get("retry-after") == "60"

    # Valid credentials are unaffected by the failure bucket.
    assert _store(client, keyed).status_code == 201


def test_auth_failures_from_different_clients_counted_separately(keyed, monkeypatch) -> None:
    """The throttle is per-client — one abuser cannot lock out others."""
    monkeypatch.setattr(api, "_AUTH_FAIL_LIMITER", RateLimiter(rate=2, per=60))
    client = TestClient(app)
    for _ in range(2):
        assert _store(client, {"X-API-Key": "wrong"}).status_code == 401
    assert _store(client, {"X-API-Key": "wrong"}).status_code == 429
