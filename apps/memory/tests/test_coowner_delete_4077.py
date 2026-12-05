"""AUDIT-MM-CO-OWNER-DELETE-AND-EVICTION-DESTROY-FOR-ALL-1 (#4077).

The idempotent store makes every tenant that sends the same bytes a
co-owner. ``delete_blob`` and the per-caller LRU eviction used to drop the
whole record, so any co-owner could destroy the blob for every tenant.
Delete and eviction are now per-owner: they remove only the caller's claim
(and its accounted share) and free the record when the owner set empties.
"""

from __future__ import annotations
import base64
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

_SRC = str(Path(__file__).resolve().parents[1] / "src")
if _SRC not in sys.path:
    sys.path.insert(0, _SRC)

from memory_app import api as api_module  # noqa: E402
from memory_app.config import settings  # noqa: E402
from memory_app.main import app  # noqa: E402
from memory_app.service import _tags_accounted_bytes  # noqa: E402

_CO_OWNERS = {"co-owner-a-4077", "co-owner-b-4077", "co-owner-i-4077"}


@pytest.fixture(autouse=True)
def _cleanup_co_records():
    yield
    for cid in [c for c, r in api_module.store._store.items() if (r.get("owners") or set()) & _CO_OWNERS]:
        api_module.store._drop(cid)


@pytest.fixture
def keyed(monkeypatch):
    """Three tenant keys bound to fixed owner identities."""
    monkeypatch.setattr(settings, "memory_api_key", None)
    monkeypatch.setattr(
        settings,
        "memory_api_key_owners",
        '{"co-a-key-4077": "co-owner-a-4077", "co-b-key-4077": "co-owner-b-4077", "co-i-key-4077": "co-owner-i-4077"}',
    )
    return {
        "a": {"X-API-Key": "co-a-key-4077"},
        "b": {"X-API-Key": "co-b-key-4077"},
        "i": {"X-API-Key": "co-i-key-4077"},
    }


def _store(client, headers, payload: bytes) -> dict:
    resp = client.post(
        "/v1/store",
        json={"owner": "ignored", "data": base64.b64encode(payload).decode("ascii"), "tags": {}},
        headers=headers,
    )
    assert resp.status_code == 201, resp.text
    return resp.json()


def _retrieve(client, headers, cid: str):
    return client.get(f"/v1/retrieve/{cid}", params={"owner": "ignored"}, headers=headers)


def test_delete_removes_only_the_callers_claim(keyed) -> None:
    client = TestClient(app)
    data = base64.b64encode(b"co-owned delete payload").decode("ascii")
    cid = None
    for who in ("a", "b"):
        resp = client.post("/v1/store", json={"owner": "ignored", "data": data, "tags": {}}, headers=keyed[who])
        assert resp.status_code == 201, resp.text
        cid = resp.json()["content_address"]
    assert cid is not None

    total_before = api_module.store._total_bytes

    # Tenant B's delete drops only B's claim — A keeps full access.
    assert client.delete(f"/v1/blobs/{cid}", params={"owner": "ignored"}, headers=keyed["b"]).status_code == 204
    record = api_module.store._store[cid]
    assert record["owners"] == {"co-owner-a-4077"}
    # B's accounted share (its owner-name bytes) is refunded.
    assert api_module.store._total_bytes == total_before - len(b"co-owner-b-4077")
    assert _retrieve(client, keyed["a"], cid).status_code == 200
    # B is no longer an owner — a plain miss, same as a stranger (#4081).
    assert _retrieve(client, keyed["b"], cid).status_code == 404

    # The last owner's delete frees the record outright.
    assert client.delete(f"/v1/blobs/{cid}", params={"owner": "ignored"}, headers=keyed["a"]).status_code == 204
    assert cid not in api_module.store._store
    assert _retrieve(client, keyed["a"], cid).status_code == 404


def test_eviction_removes_only_the_callers_claim(keyed, monkeypatch: pytest.MonkeyPatch) -> None:
    """Under byte pressure the caller's LRU claim is dropped from a shared
    record — the co-owners' access survives and only the caller's share of
    the accounting is refunded."""
    client = TestClient(app)
    payload = b"co-owned eviction payload"
    data = base64.b64encode(payload).decode("ascii")
    cid = None
    for who in ("a", "b", "i"):
        resp = client.post("/v1/store", json={"owner": "ignored", "data": data, "tags": {}}, headers=keyed[who])
        assert resp.status_code == 201, resp.text
        cid = resp.json()["content_address"]
    assert cid is not None

    # Make the shared record the intruder's LRU victim.
    api_module.store._store[cid]["last_accessed"] = datetime.now(UTC) - timedelta(days=30)

    # Size the cap so the intruder's next write fits exactly after its claim
    # on the shared record is dropped: post-eviction total is
    # T - len(i-owner); incoming accounted is D + len(i-owner) + tags cost,
    # so cap = T + D + tags admits it with zero slack. (#4079: tags are
    # accounted at parsed-structure size, not the "{}" text length.)
    total = api_module.store._total_bytes
    incoming = len(b"i" * 64) + len(b"co-owner-i-4077") + _tags_accounted_bytes({})
    monkeypatch.setattr(settings, "memory_max_total_bytes", total - len(b"co-owner-i-4077") + incoming)

    resp = _store(client, keyed["i"], b"i" * 64)
    assert resp["content_address"]

    record = api_module.store._store[cid]
    assert "co-owner-i-4077" not in record["owners"]
    assert record["owners"] == {"co-owner-a-4077", "co-owner-b-4077"}
    # Co-owners are untouched; the evicted caller lost only its claim.
    assert _retrieve(client, keyed["a"], cid).status_code == 200
    assert _retrieve(client, keyed["b"], cid).status_code == 200
    assert _retrieve(client, keyed["i"], cid).status_code == 404
