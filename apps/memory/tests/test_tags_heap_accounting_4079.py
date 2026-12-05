"""AUDIT-MM-TAGS-HEAP-AMPLIFICATION-BYPASSES-BYTE-CAP-1 (#4079).

The 64 KiB metadata cap measured the *serialized* tags JSON, but the store
keeps the parsed objects — ~16k empty lists fit in the cap while holding
~10x their accounted size, so the blob-count cap could pin gigabytes under
a ``_total_bytes`` that stayed under MEMORY_MAX_TOTAL_BYTES. Tags are now
bounded after parsing (depth + node count) and every node is charged a
heap overhead on top of the serialized length.
"""

from __future__ import annotations

import base64
import json
import sys
from pathlib import Path

from fastapi.testclient import TestClient

_SRC = str(Path(__file__).resolve().parents[1] / "src")
if _SRC not in sys.path:
    sys.path.insert(0, _SRC)

from memory_app.config import settings  # noqa: E402
from memory_app.main import app  # noqa: E402
from memory_app.service import MemoryStore, _tags_accounted_bytes  # noqa: E402


def _post_tags(client: TestClient, tags: dict, owner: str = "tags-owner", payload: bytes = b"x"):
    # Unique payload per call: identical bytes hit the idempotent path,
    # which keeps the first store's tags and never accounts the new ones.
    return client.post(
        "/v1/store",
        json={"owner": owner, "data": base64.b64encode(payload).decode("ascii"), "tags": tags},
    )


def test_flat_scalar_tags_still_store() -> None:
    client = TestClient(app)
    resp = _post_tags(client, {"env": "test", "n": 1, "ok": True, "nothing": None}, payload=b"flat")
    assert resp.status_code == 201, resp.text
    assert resp.json()["tags"]["env"] == "test"


def test_shallow_nested_tags_still_store() -> None:
    client = TestClient(app)
    resp = _post_tags(client, {"outer": {"inner": [1, 2, {"deep": "x"}]}}, payload=b"nested")
    assert resp.status_code == 201, resp.text


def test_auditor_payload_is_refused_or_fully_accounted() -> None:
    """The 16,382-empty-list payload: ~64 KiB of JSON, ~1 MB of heap.

    Either the node-count bound refuses it outright, or — if a variant
    slips under the node cap — ``accounted_bytes`` must charge the real
    parsed size, not the JSON text length.
    """
    payload = {"t": [[] for _ in range(16_382)]}
    serialized = len(json.dumps(payload).encode())
    assert serialized <= settings.memory_max_metadata_bytes  # it fit the old cap

    client = TestClient(app)
    resp = _post_tags(client, payload, payload=b"auditor-16382")
    if resp.status_code == 400:
        return  # refused by the parsed-structure bound — acceptable
    assert resp.status_code == 201, resp.text

    store = MemoryStore()
    accounted = _tags_accounted_bytes(payload)
    assert accounted > serialized * 4, "parsed heap must be charged, not JSON text length"
    blob = store.store_blob("tags-owner", b"x", payload)
    assert blob.size == 1


def test_deeply_nested_tags_rejected() -> None:
    client = TestClient(app)
    nested: dict = {"leaf": 1}
    for key in reversed("abcdefghijklmnopq"):
        nested = {key: nested}
    resp = _post_tags(client, nested, payload=b"deep")
    assert resp.status_code == 400, resp.text


def test_node_overhead_counts_toward_store_cap() -> None:
    """Many small containers must consume the byte cap at ~real heap size."""
    store = MemoryStore()
    # ~4000 empty lists ≈ 12 KB serialized but ~4000 nodes × 64 B charged.
    tags = {"t": [[] for _ in range(4000)]}
    blob = store.store_blob("tags-owner", b"x", tags)
    record = store._store[blob.content_address]
    serialized = len(json.dumps(tags).encode())
    assert record["accounted_bytes"] >= serialized + 4000 * 32
