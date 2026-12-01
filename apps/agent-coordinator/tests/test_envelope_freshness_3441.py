"""#3441 pins: envelope replay-protection gaps closed.

The signed-envelope freshness check had four holes: the nonce was optional
(a nonce-less envelope replayed as new for the whole window), the signed
``ttl`` was unbounded and widened the freshness window both directions
(``abs()`` let future-dated envelopes pass), and the nonce dedup TTL was
anchored at receipt rather than at the envelope timestamp. These tests pin
``_check_envelope_freshness`` directly: nonce required in enforce, ttl
capped, future-dated rejected beyond skew, and the dedup TTL anchored at
``sent_at``.
"""

from __future__ import annotations

import time
from datetime import UTC, datetime, timedelta

import pytest

from agent_app.config import settings
from agent_app.routers.messages import SendMessageRequest, _check_envelope_freshness
from agent_app.services import nonce_store


@pytest.fixture(autouse=True)
def _clear_nonce_memory():
    store = nonce_store.get_nonce_store()
    store._memory.clear()
    yield
    store._memory.clear()


def _req(**overrides) -> SendMessageRequest:
    base = {
        "sender": "agent-a",
        "recipient": "agent-b",
        "content": {"text": "hi"},
        "message_type": "direct",
        "encrypt": False,
        "ttl": 300,
        "timestamp": datetime.now(UTC).isoformat(),
        "nonce": "nonce-1",
    }
    base.update(overrides)
    return SendMessageRequest(**base)


def _mode(monkeypatch, mode: str) -> None:
    monkeypatch.setattr(settings, "agent_msg_signature_mode", mode)


class TestNonceRequiredInEnforce:
    async def test_enforce_rejects_nonce_less_envelope(self, monkeypatch):
        _mode(monkeypatch, "enforce")
        assert await _check_envelope_freshness(_req(nonce=None)) == "missing_nonce"

    async def test_advisory_keeps_nonce_optional(self, monkeypatch):
        _mode(monkeypatch, "advisory")
        assert await _check_envelope_freshness(_req(nonce=None)) is None

    async def test_disabled_keeps_nonce_optional(self, monkeypatch):
        _mode(monkeypatch, "disabled")
        assert await _check_envelope_freshness(_req(nonce=None)) is None


class TestTimestampBounds:
    async def test_future_beyond_skew_rejected(self, monkeypatch):
        _mode(monkeypatch, "enforce")
        future = (datetime.now(UTC) + timedelta(seconds=settings.agent_msg_max_skew_seconds + 30)).isoformat()
        assert await _check_envelope_freshness(_req(timestamp=future)) == "future_timestamp"

    async def test_future_within_skew_allowed(self, monkeypatch):
        _mode(monkeypatch, "enforce")
        future = (datetime.now(UTC) + timedelta(seconds=settings.agent_msg_max_skew_seconds - 10)).isoformat()
        assert await _check_envelope_freshness(_req(timestamp=future, nonce="n-future")) is None

    async def test_huge_ttl_cannot_widen_window(self, monkeypatch):
        """ttl=1e9 used to stretch freshness to ~11 days; now capped."""
        _mode(monkeypatch, "enforce")
        past = (datetime.now(UTC) - timedelta(seconds=settings.agent_msg_max_ttl_seconds + 100)).isoformat()
        req = _req(timestamp=past, ttl=10**9, nonce="n-old")
        assert await _check_envelope_freshness(req) == "stale_timestamp"

    async def test_ttl_within_cap_still_extends_window(self, monkeypatch):
        """A modest ttl still widens freshness past the bare skew."""
        _mode(monkeypatch, "enforce")
        past = (datetime.now(UTC) - timedelta(seconds=settings.agent_msg_max_skew_seconds + 60)).isoformat()
        req = _req(timestamp=past, ttl=settings.agent_msg_max_ttl_seconds, nonce="n-mid")
        # age ≈ skew+60 < window = max_ttl (3600) → fresh
        assert await _check_envelope_freshness(req) is None


class TestNonceDedupAnchoredAtSentAt:
    async def test_nonce_ttl_covers_remaining_freshness_not_full_window(self, monkeypatch):
        """An envelope signed 200 s ago keeps its nonce ~100 s, not 300 s."""
        _mode(monkeypatch, "enforce")
        past = (datetime.now(UTC) - timedelta(seconds=200)).isoformat()
        req = _req(timestamp=past, ttl=300, nonce="n-anchor")
        assert await _check_envelope_freshness(req) is None

        key = "agentnonce:msg:agent-a:n-anchor"
        entry = nonce_store.get_nonce_store()._memory.get(key)
        assert entry is not None
        remaining = entry[1] - time.time()
        # window=300, age≈200 → TTL ≈ 100. Old code stored the full 300.
        assert 40 < remaining < 160
