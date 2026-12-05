"""AUDIT-MM-TTL-ABSOLUTE-INVISIBLE-AND-EXPIRY-LAZY-1 (#4085).

TTL contract is now extend-on-write: every successful store or
co-owner admission renews ``expires_at`` from that write's clock, so a
tenant admitted late in the window keeps the blob for a full TTL of its
own. ``expires_at`` is returned in store and retrieve responses, and a
periodic sweep frees expired records without waiting for a write.
"""

from __future__ import annotations

import asyncio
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
from memory_app.main import _expiry_sweep_loop  # noqa: E402
from memory_app.main import app  # noqa: E402

_TTL_OWNERS = {"ttl-owner-4085"}


@pytest.fixture(autouse=True)
def _clean_store():
    for cid in list(api_module.store._store):
        api_module.store._drop(cid)
    yield
    for cid in list(api_module.store._store):
        api_module.store._drop(cid)


def _store(client, payload: bytes = b"ttl blob", tags: dict | None = None):
    return client.post(
        "/v1/store",
        json={"owner": "ttl-owner-4085", "data": base64.b64encode(payload).decode("ascii"), "tags": tags or {}},
    )


def test_store_and_retrieve_expose_expires_at() -> None:
    client = TestClient(app)
    monkeypatch_ttl = settings.memory_blob_ttl_seconds
    try:
        settings.memory_blob_ttl_seconds = 3600
        resp = _store(client)
        assert resp.status_code == 201, resp.text
        body = resp.json()
        assert body["expires_at"] is not None
        expiry = datetime.fromisoformat(body["expires_at"])
        assert expiry > datetime.now(UTC) + timedelta(hours=0.9)

        cid = body["content_address"]
        got = client.get(f"/v1/retrieve/{cid}", params={"owner": "ttl-owner-4085"})
        assert got.status_code == 200
        assert got.json()["expires_at"] == body["expires_at"]
    finally:
        settings.memory_blob_ttl_seconds = monkeypatch_ttl


def test_restore_extends_ttl_for_every_owner() -> None:
    """Extend-on-write: a re-store late in the window renews expires_at,
    so a co-owner admitted on day 6 does not lose the blob on day 7."""
    client = TestClient(app)
    saved_ttl = settings.memory_blob_ttl_seconds
    try:
        settings.memory_blob_ttl_seconds = 3600
        first = _store(client)
        cid = first.json()["content_address"]
        # Simulate day 6: the record's expiry is nearly spent.
        api_module.store._store[cid]["expires_at"] = datetime.now(UTC) + timedelta(seconds=30)
        second = _store(client, payload=b"ttl blob")  # same bytes -> re-store path
        assert second.status_code == 201, second.text
        renewed = datetime.fromisoformat(second.json()["expires_at"])
        assert renewed > datetime.now(UTC) + timedelta(hours=0.9), "re-store must renew expires_at"
    finally:
        settings.memory_blob_ttl_seconds = saved_ttl


def test_ttl_disabled_returns_null_expires_at() -> None:
    client = TestClient(app)
    saved_ttl = settings.memory_blob_ttl_seconds
    try:
        settings.memory_blob_ttl_seconds = 0
        resp = _store(client, payload=b"no ttl blob")
        assert resp.status_code == 201, resp.text
        assert resp.json()["expires_at"] is None
        got = client.get(f"/v1/retrieve/{resp.json()['content_address']}", params={"owner": "ttl-owner-4085"})
        assert got.json()["expires_at"] is None
    finally:
        settings.memory_blob_ttl_seconds = saved_ttl


def test_sweep_frees_expired_without_a_write(monkeypatch: pytest.MonkeyPatch) -> None:
    """The periodic sweep drops expired records on its own — no write or
    retrieve needed to reclaim the heap."""
    client = TestClient(app)
    saved_ttl = settings.memory_blob_ttl_seconds
    saved_interval = settings.memory_sweep_interval_seconds
    try:
        settings.memory_blob_ttl_seconds = 3600
        settings.memory_sweep_interval_seconds = 86400  # sweep must not fire during setup
        resp = _store(client, payload=b"sweep me")
        cid = resp.json()["content_address"]
        assert cid in api_module.store._store
        # Age the record past expiry, then run one sweep tick manually.
        api_module.store._store[cid]["expires_at"] = datetime.now(UTC) - timedelta(seconds=1)

        async def one_tick() -> None:
            task = asyncio.create_task(_expiry_sweep_loop())
            await asyncio.sleep(0.05)
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

        # _expiry_sweep_loop sleeps the configured interval first — patch it
        # small for the tick, restore after.
        settings.memory_sweep_interval_seconds = 0.01
        asyncio.run(one_tick())
        settings.memory_sweep_interval_seconds = saved_interval
        assert cid not in api_module.store._store, "sweep did not free the expired record"
    finally:
        settings.memory_blob_ttl_seconds = saved_ttl
        settings.memory_sweep_interval_seconds = saved_interval
