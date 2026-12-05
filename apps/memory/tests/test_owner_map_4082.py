"""AUDIT-MM-OWNER-MAP-ENTRIES-UNVALIDATED-1 (#4082).

``MEMORY_API_KEY_OWNERS`` entries used to be never validated: an empty owner
let the caller name any owner, an empty key matched a request with no
``X-API-Key`` header, and a malformed map degraded to "no keys" — open under
``MEMORY_OPEN_MODE=true`` — while the startup log blamed missing
configuration. The map is now validated once (non-empty string keys and
owners, JSON object), parsed once per raw value, and every bad shape refuses
to start / fails closed at request time.
"""

from __future__ import annotations

import base64
import sys
from pathlib import Path

import pytest

_SRC = str(Path(__file__).resolve().parents[1] / "src")
if _SRC not in sys.path:
    sys.path.insert(0, _SRC)

from fastapi.testclient import TestClient  # noqa: E402

import memory_app.api as api  # noqa: E402
from memory_app.config import settings  # noqa: E402
from memory_app.main import app, startup  # noqa: E402


@pytest.mark.parametrize(
    "raw",
    [
        "{not json",
        '["a", "b"]',
        '"just-a-string"',
        '{"key": 1}',
        '{"key": null}',
        '{"": "owner"}',
        '{"   ": "owner"}',
        '{"key": ""}',
        '{"key": "   "}',
        '{"key": ["owner"]}',
    ],
)
def test_parse_rejects_malformed_shapes(raw: str, monkeypatch) -> None:
    monkeypatch.setattr(settings, "memory_api_key_owners", raw)
    with pytest.raises(ValueError):
        api._key_owner_map()


@pytest.mark.parametrize(
    "raw",
    [
        None,
        "",
        "{}",
        '{"tenant-a-key": "tenant-a", "tenant-b-key": "tenant-b"}',
    ],
)
def test_parse_accepts_valid_shapes(raw: str | None, monkeypatch) -> None:
    monkeypatch.setattr(settings, "memory_api_key_owners", raw)
    assert isinstance(api._key_owner_map(), dict)


async def test_startup_refuses_malformed_map(monkeypatch) -> None:
    monkeypatch.setattr(settings, "memory_api_key_owners", '{"key": ""}')
    monkeypatch.setattr(settings, "memory_api_key", None)
    with pytest.raises(RuntimeError, match="MEMORY_API_KEY_OWNERS"):
        await startup()


def test_malformed_map_fails_closed_at_request_time(monkeypatch) -> None:
    """If a malformed map ever reaches a running process, requests get 503 —
    never the silent 'no keys' open mode the old code degraded to."""
    monkeypatch.setattr(settings, "memory_api_key", None)
    monkeypatch.setattr(settings, "memory_api_key_owners", '{"key": ""}')
    client = TestClient(app)
    resp = client.post(
        "/v1/store",
        json={"owner": "anyone", "data": base64.b64encode(b"x").decode("ascii"), "tags": {}},
    )
    assert resp.status_code == 503


def test_owner_map_is_parsed_once_per_config(monkeypatch) -> None:
    calls = 0
    real_parse = api._parse_key_owner_map

    def _counting_parse(raw):
        nonlocal calls
        calls += 1
        return real_parse(raw)

    monkeypatch.setattr(api, "_parse_key_owner_map", _counting_parse)
    monkeypatch.setattr(settings, "memory_api_key_owners", '{"k": "o"}')

    first = api._key_owner_map()
    second = api._key_owner_map()
    assert first == second == {"k": "o"}
    assert calls == 1
