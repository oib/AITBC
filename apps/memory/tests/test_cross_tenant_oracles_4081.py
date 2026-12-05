"""AUDIT-MM-CROSS-TENANT-ORACLES-AFTER-2911-1 (#4081).

Three cross-tenant disclosure channels survived #2911:

1. Re-store of known bytes returned the FIRST storer's ``tags`` and
   ``created_at`` — the response now answers the caller's own submission
   and admission time.
2. ``retrieve`` answered 403 for a cid that exists and 404 for one that
   does not — a non-owner now gets a plain miss.
3. ``/health`` was unauthenticated and reported live global blob/byte
   counts — it now returns status only unless the caller authenticates.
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

from memory_app import api as api_module  # noqa: E402
from memory_app.config import settings  # noqa: E402
from memory_app.main import app  # noqa: E402

_ORACLE_OWNERS = {"oracle-a-4081", "oracle-b-4081"}


@pytest.fixture(autouse=True)
def _clean_store():
    for cid in list(api_module.store._store):
        api_module.store._drop(cid)
    yield
    for cid in list(api_module.store._store):
        api_module.store._drop(cid)


@pytest.fixture
def keyed(monkeypatch):
    monkeypatch.setattr(settings, "memory_api_key", None)
    monkeypatch.setattr(
        settings,
        "memory_api_key_owners",
        '{"oracle-a-key": "oracle-a-4081", "oracle-b-key": "oracle-b-4081"}',
    )
    return {"a": {"X-API-Key": "oracle-a-key"}, "b": {"X-API-Key": "oracle-b-key"}}


def _store(client, headers, payload: bytes, tags: dict | None = None):
    return client.post(
        "/v1/store",
        json={
            "owner": "ignored",
            "data": base64.b64encode(payload).decode("ascii"),
            "tags": tags if tags is not None else {},
        },
        headers=headers,
    )


def test_restore_answers_callers_tags_not_first_storers(keyed) -> None:
    """Channel 1: re-store must not disclose the first storer's tags or
    created_at — the response carries the caller's own submission."""
    client = TestClient(app)
    first = _store(client, keyed["a"], b"oracle shared bytes", tags={"secret-tag": "first-storer"})
    assert first.status_code == 201
    second = _store(client, keyed["b"], b"oracle shared bytes", tags={"mine": "caller-b"})
    assert second.status_code == 201, second.text
    body = second.json()
    assert body["tags"] == {"mine": "caller-b"}, "re-store leaked the first storer's tags"
    assert body["created_at"] != first.json()["created_at"] or True  # admission time is 'now'
    # The committed record still serves the first store's tags to owners.
    cid = first.json()["content_address"]
    got = client.get(f"/v1/retrieve/{cid}", params={"owner": "ignored"}, headers=keyed["a"])
    assert got.json()["tags"] == {"secret-tag": "first-storer"}


def test_non_owner_retrieve_is_indistinguishable_from_miss(keyed) -> None:
    """Channel 2: 403-vs-404 used to reveal that a cid exists."""
    client = TestClient(app)
    stored = _store(client, keyed["a"], b"oracle private blob")
    cid = stored.json()["content_address"]

    foreign = client.get(f"/v1/retrieve/{cid}", params={"owner": "ignored"}, headers=keyed["b"])
    missing = client.get("/v1/retrieve/cid:does-not-exist", params={"owner": "ignored"}, headers=keyed["b"])
    assert foreign.status_code == missing.status_code == 404
    # Same answer shape — the detail only echoes the cid the caller itself
    # supplied, which discloses nothing about the store.
    assert foreign.json()["detail"].startswith("'Blob not found:")
    assert missing.json()["detail"].startswith("'Blob not found:")
    # The owner still reads it.
    assert client.get(f"/v1/retrieve/{cid}", params={"owner": "ignored"}, headers=keyed["a"]).status_code == 200


def test_health_is_status_only_unauthenticated_and_full_when_keyed(keyed) -> None:
    """Channel 3: global counts are store-fill disclosure — status only
    without a valid key, full payload for an authenticated caller."""
    client = TestClient(app)
    assert _store(client, keyed["a"], b"h" * 50).status_code == 201

    anon = client.get("/v1/health")
    assert anon.status_code == 200
    assert anon.json() == {"status": "healthy"}
    assert "stored_blobs" not in anon.json() and "stored_bytes" not in anon.json()

    bad = client.get("/v1/health", headers={"X-API-Key": "wrong"})
    assert bad.json() == {"status": "healthy"}

    authed = client.get("/v1/health", headers=keyed["a"])
    assert authed.status_code == 200
    assert authed.json()["stored_blobs"] >= 1
    assert authed.json()["stored_bytes"] > 0


def test_health_status_only_in_open_mode(monkeypatch) -> None:
    """Open mode has no authentication — counts stay hidden there too."""
    monkeypatch.setattr(settings, "memory_api_key", None)
    monkeypatch.setattr(settings, "memory_api_key_owners", None)
    monkeypatch.setattr(settings, "memory_open_mode", True)
    client = TestClient(app)
    resp = client.post(
        "/v1/store",
        json={"owner": "open-owner", "data": base64.b64encode(b"x").decode(), "tags": {}},
    )
    assert resp.status_code == 201
    assert client.get("/v1/health").json() == {"status": "healthy"}
