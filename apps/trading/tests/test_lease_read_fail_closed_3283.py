"""Pins for #3283 (AUDIT-TRADING-LEASE-TOKEN-STATE-FAILS-OPEN).

When ``OfferLeaseTracker`` has Redis configured, a read error in
``lease_token_state``/``validate_lease`` must propagate so the router's
fail-closed guards engage (REST 503, WS close). Answering from the
in-memory maps — empty while Redis is up — reported "no active lease" and
let a foreign caller rebind a victim's ``token_hash``.
"""

from __future__ import annotations

import time
from typing import Any
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from trading_service.services.lease_tracker import LEASE_PREFIX, OfferLeaseTracker, hash_lease_token

NODE = "node-3283"
KEY = f"{LEASE_PREFIX}{NODE}"


class _ReadFailRedis:
    """Minimal ``redis.asyncio`` stand-in: writes land, reads can be failed."""

    def __init__(self) -> None:
        self.hashes: dict[str, dict[str, str]] = {}
        self.ttls: dict[str, int] = {}
        self.fail_reads = False

    async def ping(self) -> bool:
        return True

    async def hset(self, key: str, mapping: dict[str, str]) -> int:
        self.hashes.setdefault(key, {}).update(mapping)
        return len(mapping)

    async def expire(self, key: str, seconds: int) -> bool:
        self.ttls[key] = seconds
        return True

    async def exists(self, key: str) -> int:
        return int(key in self.hashes)

    async def hmget(self, key: str, *fields: str) -> list[Any]:
        if self.fail_reads:
            raise RuntimeError("redis read timeout")
        h = self.hashes.get(key, {})
        return [h.get(f) for f in fields]

    async def hget(self, key: str, field: str) -> Any:
        if self.fail_reads:
            raise RuntimeError("redis read timeout")
        return self.hashes.get(key, {}).get(field)

    async def delete(self, key: str) -> int:
        self.ttls.pop(key, None)
        return int(self.hashes.pop(key, None) is not None)

    async def aclose(self) -> None:
        return None


async def _tracker_with(fake: _ReadFailRedis) -> OfferLeaseTracker:
    tracker = OfferLeaseTracker("redis://mock:6379/0")
    with patch("redis.asyncio.Redis.from_url", return_value=fake):
        await tracker.start()
    assert tracker.using_redis
    return tracker


class TestReadErrorsFailClosed:
    async def test_lease_token_state_propagates_read_error(self) -> None:
        fake = _ReadFakeSeeded()
        tracker = await _tracker_with(fake)
        fake.fail_reads = True
        with pytest.raises(RuntimeError, match="read timeout"):
            await tracker.lease_token_state(NODE)

    async def test_validate_lease_propagates_read_error(self) -> None:
        fake = _ReadFakeSeeded()
        tracker = await _tracker_with(fake)
        fake.fail_reads = True
        with pytest.raises(RuntimeError, match="read timeout"):
            await tracker.validate_lease(NODE)

    async def test_no_redis_mode_still_uses_memory(self) -> None:
        """The in-memory fallback is only for the no-Redis mode chosen at start."""
        tracker = OfferLeaseTracker("")  # empty URL -> no redis
        await tracker.start()
        assert not tracker.using_redis
        expiry = await tracker.register_subscriber(node_id=NODE, chain_id="c", duration=30, token_hash="h")
        assert expiry > time.time()
        assert await tracker.lease_token_state(NODE) == (True, "h")
        assert await tracker.validate_lease(NODE) is True

    def test_subscribe_returns_503_and_leaves_token_hash(self) -> None:
        """REST pin: a Redis read error yields 503 and the stored binding
        is untouched — no fresh token is issued over the victim's lease."""
        import asyncio

        from trading_service.main import app
        from trading_service.state import get_subscription_service

        fake = _ReadFakeSeeded()
        tracker = OfferLeaseTracker("redis://mock:6379/0")

        async def _seed() -> None:
            with patch("redis.asyncio.Redis.from_url", return_value=fake):
                await tracker.start()
            await tracker.register_subscriber(
                node_id=NODE, chain_id="ait-hub", duration=300, token_hash=hash_lease_token("victim-token")
            )

        asyncio.run(_seed())
        fake.fail_reads = True
        stored_before = dict(fake.hashes[KEY])

        svc = get_subscription_service()
        previous = svc._lease_tracker
        svc.set_lease_tracker(tracker)
        try:
            client = TestClient(app, headers={"X-Trading-Api-Key": "test-trading-key"})
            resp = client.post("/v1/trading/offers/subscribe", json={"node_id": NODE, "chain_id": "ait-hub"})
            assert resp.status_code == 503, resp.text
            assert resp.json()["error"] == "lease store unavailable"
        finally:
            svc._lease_tracker = previous

        assert fake.hashes[KEY] == stored_before
        assert fake.hashes[KEY]["token_hash"] == hash_lease_token("victim-token")


class _ReadFakeSeeded(_ReadFailRedis):
    """Pre-seeded active lease so reads have something to fail on."""

    def __init__(self) -> None:
        super().__init__()
        expiry = time.time() + 300
        self.hashes[KEY] = {
            "node_id": NODE,
            "chain_id": "ait-hub",
            "expiry": str(expiry),
            "token_hash": hash_lease_token("victim-token"),
        }
