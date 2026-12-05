"""AUDIT-MM-NO-PER-OWNER-QUOTA-STARVES-OTHER-TENANTS-1 (#4080).

Every store bound was global: one tenant could fill MEMORY_MAX_TOTAL_BYTES
and, since #2911 made eviction caller-namespace only, every other tenant's
store answered 507 until the filler's blobs expired. Each owner now has a
configured share of the blob-count and byte bounds; exceeding it refuses
that tenant alone — the 507 names the quota.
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

_QUOTA_OWNERS = {"quota-a-4080", "quota-b-4080"}


@pytest.fixture(autouse=True)
def _clean_store():
    """The store is shared across the suite — quota math needs a
    deterministic heap, so drop everything before and after each test."""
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
        '{"quota-a-key": "quota-a-4080", "quota-b-key": "quota-b-4080"}',
    )
    return {"a": {"X-API-Key": "quota-a-key"}, "b": {"X-API-Key": "quota-b-key"}}


def _store(client, headers, payload: bytes):
    return client.post(
        "/v1/store",
        json={"owner": "ignored", "data": base64.b64encode(payload).decode("ascii"), "tags": {}},
        headers=headers,
    )


def test_tenant_fill_refuses_only_that_tenant(keyed, monkeypatch: pytest.MonkeyPatch) -> None:
    """Auditor pin: A fills its quota -> A's next store 507s naming the
    quota, B's store still answers 201."""
    client = TestClient(app)
    # Quarter-share defaults over tiny bounds: A gets ~500 bytes / 1 blob.
    monkeypatch.setattr(settings, "memory_max_total_bytes", 2000)
    monkeypatch.setattr(settings, "memory_max_blobs", 4)
    monkeypatch.setattr(settings, "memory_owner_max_byte_share", 0.25)
    monkeypatch.setattr(settings, "memory_owner_max_blob_share", 0.25)

    # A's quota: 1 blob / 500 bytes — one 300-byte blob fits, a second does not.
    first = _store(client, keyed["a"], b"a" * 300)
    assert first.status_code == 201, first.text

    second = _store(client, keyed["a"], b"a2" * 300)
    assert second.status_code == 507, second.text
    assert "owner quota" in second.json()["detail"], second.json()["detail"]

    # B is untouched by A's fill — its own quota is empty.
    other = _store(client, keyed["b"], b"b" * 300)
    assert other.status_code == 201, other.text


def test_quota_is_hard_refusal_until_tenant_deletes(keyed, monkeypatch: pytest.MonkeyPatch) -> None:
    """At quota the tenant is refused — its own data is NOT silently
    LRU-evicted to admit the write. Deleting frees quota explicitly."""
    client = TestClient(app)
    monkeypatch.setattr(settings, "memory_max_total_bytes", 4000)
    monkeypatch.setattr(settings, "memory_owner_max_byte_share", 0.3)  # 1200 B
    monkeypatch.setattr(settings, "memory_owner_max_blob_share", 1.0)

    # ~378 B accounted each vs the 1200 B quota (post-#4079 tags carry a
    # per-node heap charge): three fit, the fourth refuses.
    stored = [_store(client, keyed["a"], tag * 100) for tag in (b"one", b"two", b"six")]
    assert all(r.status_code == 201 for r in stored), [r.text for r in stored]
    refused = _store(client, keyed["a"], b"ten" * 100)
    assert refused.status_code == 507, refused.text
    assert "owner quota" in refused.json()["detail"]
    # Nothing of A's was evicted to make room.
    for resp in stored:
        cid = resp.json()["content_address"]
        assert client.get(f"/v1/retrieve/{cid}", params={"owner": "ignored"}, headers=keyed["a"]).status_code == 200

    # Explicit delete frees quota; the same write now succeeds.
    cid = stored[0].json()["content_address"]
    assert client.delete(f"/v1/blobs/{cid}", params={"owner": "ignored"}, headers=keyed["a"]).status_code == 204
    retried = _store(client, keyed["a"], b"ten" * 100)
    assert retried.status_code == 201, retried.text


def test_coowned_record_counts_full_accounted_per_owner(keyed, monkeypatch: pytest.MonkeyPatch) -> None:
    """A co-owned record charges its full accounted_bytes against EVERY
    owner's quota — co-ownership can't hide usage from the share."""
    client = TestClient(app)
    monkeypatch.setattr(settings, "memory_max_total_bytes", 4000)
    monkeypatch.setattr(settings, "memory_owner_max_byte_share", 1.0)
    monkeypatch.setattr(settings, "memory_owner_max_blob_share", 1.0)

    payload = b"shared-by-quota-tenant"
    a = _store(client, keyed["a"], payload)
    assert a.status_code == 201, a.text
    cid = a.json()["content_address"]
    b = _store(client, keyed["b"], payload)
    assert b.status_code == 201, b.text

    accounted = api_module.store._store[cid]["accounted_bytes"]
    for owner in _QUOTA_OWNERS:
        used_bytes, used_blobs = api_module.store._owner_usage(owner)
        assert used_bytes >= accounted, f"{owner} usage {used_bytes} should cover the shared record"
        assert used_blobs == 1
