"""MEM-LATENT-BOUNDS-1 (#3860): the idempotent store path grew a blob's
owner set without bound — open mode let a caller store identical bytes
under arbitrarily many distinct owners, bypassing the store caps."""

from __future__ import annotations

import base64

import pytest
from fastapi.testclient import TestClient

from memory_app import api as api_module
from memory_app.config import settings
from memory_app.main import app
from memory_app.service import StoreFullError


@pytest.mark.unit
def test_owner_set_is_capped(monkeypatch: pytest.MonkeyPatch) -> None:
    """Past memory_max_blob_owners distinct owners the store refuses (507),
    and the owner set stays bounded."""
    monkeypatch.setattr(settings, "memory_max_blob_owners", 3)
    client = TestClient(app)
    data = base64.b64encode(b"owner-cap-payload").decode("ascii")

    cids = set()
    for i in range(3):
        resp = client.post("/v1/store", json={"owner": f"cap-owner-{i}", "data": data, "tags": {}})
        assert resp.status_code == 201, resp.text
        cids.add(resp.json()["content_address"])
    assert len(cids) == 1  # same bytes -> same cid, idempotent path

    # Fourth distinct owner exceeds the cap.
    resp = client.post("/v1/store", json={"owner": "cap-owner-3", "data": data, "tags": {}})
    assert resp.status_code == 507

    record = api_module.store._store[cids.pop()]
    assert len(record["owners"]) == 3


@pytest.mark.unit
def test_existing_owner_still_reads_writes_after_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    """Re-storing under an already-recorded owner is not refused by the cap."""
    monkeypatch.setattr(settings, "memory_max_blob_owners", 2)
    client = TestClient(app)
    data = base64.b64encode(b"owner-cap-existing").decode("ascii")
    for owner in ("cap-a", "cap-b"):
        assert client.post("/v1/store", json={"owner": owner, "data": data, "tags": {}}).status_code == 201
    # Same owners again — idempotent hits, no growth.
    for owner in ("cap-a", "cap-b"):
        assert client.post("/v1/store", json={"owner": owner, "data": data, "tags": {}}).status_code == 201


@pytest.mark.unit
def test_owner_bytes_count_toward_accounting(monkeypatch: pytest.MonkeyPatch) -> None:
    """Each admitted owner adds its byte length to accounted_bytes and the
    store total, so MEMORY_MAX_TOTAL_BYTES still binds owner growth."""
    monkeypatch.setattr(settings, "memory_max_blob_owners", 100)
    store = api_module.store
    before_total = store._total_bytes
    blob = store.store_blob("acct-owner-1", b"acct-payload")
    record = store._store[blob.content_address]
    accounted_after_first = record["accounted_bytes"]
    store.store_blob("acct-owner-2", b"acct-payload")
    record = store._store[blob.content_address]
    assert record["accounted_bytes"] == accounted_after_first + len("acct-owner-2")
    assert store._total_bytes == before_total + record["accounted_bytes"]


@pytest.mark.unit
def test_owner_admission_refused_when_store_bytes_full(monkeypatch: pytest.MonkeyPatch) -> None:
    """A new owner that would push the store over MEMORY_MAX_TOTAL_BYTES is
    refused rather than silently growing the heap."""
    monkeypatch.setattr(settings, "memory_max_blob_owners", 100)
    store = api_module.store
    store.store_blob("full-owner-1", b"full-payload")
    monkeypatch.setattr(settings, "memory_max_total_bytes", store._total_bytes)
    with pytest.raises(StoreFullError):
        store.store_blob("full-owner-2", b"full-payload")
