"""AUDIT-MM-TESTS-MISS-ENCRYPTION-BASE64-COOWNER-REPLICATE-1 (#4090).

The row's named gaps were closed by the sibling audit fixes (#4084
strict base64 -> 400, #4085 TTL contract + periodic sweep, #4077
co-owner delete/eviction, #4086 encryption fail-closed, #4083 non-ASCII
key material). What remained was structural: the suite shared one
process-global store and cleaned it up by owner-name prefixes. The
conftest now hands every test a fresh ``MemoryStore`` through
``api_module.store``, so these pins cover the two leftovers — proof the
isolation holds, and a non-ASCII owner end to end (owner bytes feed the
accounting math via UTF-8 encode).
"""

from __future__ import annotations

import base64

import pytest
from fastapi.testclient import TestClient

from memory_app import api as api_module
from memory_app.main import app


def _store(client: TestClient, owner: str, payload: bytes) -> dict:
    resp = client.post(
        "/v1/store",
        json={"owner": owner, "data": base64.b64encode(payload).decode("ascii"), "tags": {}},
    )
    assert resp.status_code == 201, resp.text
    return resp.json()


@pytest.mark.unit
def test_api_store_starts_empty_for_every_test() -> None:
    """The conftest fixture swapped in a fresh store — nothing a previous
    test wrote can leak into this one."""
    assert api_module.store._store == {}
    assert api_module.store._total_bytes == 0


@pytest.mark.unit
def test_non_ascii_owner_round_trips() -> None:
    """A non-ASCII owner name is valid tenant identity: store, retrieve
    and delete all work, and the owner bytes are accounted in UTF-8."""
    client = TestClient(app)
    owner = "tenant-λ-4090"
    body = _store(client, owner, b"non-ascii owner blob")
    cid = body["content_address"]

    record = api_module.store._store[cid]
    assert owner in record["owners"]
    # accounted_bytes charges len(owner.encode("utf-8")) — λ is 2 bytes.
    assert record["accounted_bytes"] >= len(b"non-ascii owner blob") + len(owner.encode("utf-8"))

    got = client.get(f"/v1/retrieve/{cid}", params={"owner": owner})
    assert got.status_code == 200
    assert base64.b64decode(got.json()["data"]) == b"non-ascii owner blob"

    # Co-owner admission under the same non-ASCII name stays consistent.
    second = _store(client, owner, b"non-ascii owner blob")
    assert second["content_address"] == cid
    assert client.delete(f"/v1/blobs/{cid}", params={"owner": owner}).status_code == 204
    assert client.get(f"/v1/retrieve/{cid}", params={"owner": owner}).status_code == 404
