"""#4937 pin: the mesh price oracle client.

``aitbc.oracles.mesh_oracle`` is the single on-mesh price source the bridge
consumers (wallet estimate/sell quote, exchange band, monitor payout) read
when ``AITBC_PRICE_ORACLE_URL`` points at the coordinator ``/v1/oracle``
endpoint. These tests pin the env contract, payload validation, freshness
semantics (manual overrides never stale) and the snapshot cache that keeps
one run on one price set.
"""

from __future__ import annotations

import json
import time
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from unittest.mock import patch

import pytest

from aitbc.oracles import mesh_oracle
from aitbc.oracles.mesh_oracle import MeshPrice


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch):
    for var in (
        "AITBC_PRICE_ORACLE_URL",
        "AITBC_PRICE_ORACLE_API_KEY",
        "AITBC_PRICE_ORACLE_CACHE_TTL",
        "COORDINATOR_API_KEY",
        "AGENT_COORDINATOR_API_KEY",
        "MINER_API_KEY",
    ):
        monkeypatch.delenv(var, raising=False)
    mesh_oracle._reset_cache_for_tests()
    yield
    mesh_oracle._reset_cache_for_tests()


class _FakeResp:
    def __init__(self, payload):
        self._body = json.dumps(payload).encode()

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


def _prices_payload(**overrides):
    now = datetime.now(UTC).isoformat()
    prices = {
        "ETH/USD": {"pair": "ETH/USD", "price": "3000", "source": "aggregated", "timestamp": now, "confidence": 0.9},
        "ETH/EUR": {"pair": "ETH/EUR", "price": "2550", "source": "aggregated", "timestamp": now, "confidence": 0.9},
        "AIT/USD": {"pair": "AIT/USD", "price": "0.30", "source": "manual", "timestamp": now, "confidence": 1.0},
    }
    prices.update(overrides)
    return {"prices": prices, "count": len(prices), "timestamp": now}


class TestEnvContract:
    def test_url_unset_means_disabled(self):
        assert mesh_oracle.oracle_url() is None
        assert mesh_oracle.get_prices() is None

    def test_url_stripped_and_trailing_slash_removed(self, monkeypatch):
        monkeypatch.setenv("AITBC_PRICE_ORACLE_URL", "  http://127.0.0.1:8203/  ")
        assert mesh_oracle.oracle_url() == "http://127.0.0.1:8203"

    def test_api_key_precedence(self, monkeypatch):
        monkeypatch.setenv("MINER_API_KEY", "miner-key")
        assert mesh_oracle.api_key() == "miner-key"
        monkeypatch.setenv("COORDINATOR_API_KEY", "coord-key")
        assert mesh_oracle.api_key() == "coord-key"
        monkeypatch.setenv("AITBC_PRICE_ORACLE_API_KEY", "dedicated")
        assert mesh_oracle.api_key() == "dedicated"


class TestMeshPrice:
    def test_manual_override_never_stale(self):
        mp = MeshPrice(pair="AIT/USD", price=Decimal("1"), source="manual", timestamp=0.0)
        assert mp.age_seconds() == 0.0

    def test_missing_timestamp_is_inf(self):
        mp = MeshPrice(pair="ETH/USD", price=Decimal("1"), source="aggregated", timestamp=None)
        assert mp.age_seconds() == float("inf")

    def test_fresh_timestamp_small_age(self):
        mp = MeshPrice(
            pair="ETH/USD",
            price=Decimal("1"),
            source="aggregated",
            timestamp=time.time() - 30,
        )
        assert 25 <= mp.age_seconds() <= 40

    def test_stale_timestamp_large_age(self):
        mp = MeshPrice(
            pair="ETH/USD",
            price=Decimal("1"),
            source="aggregated",
            timestamp=time.time() - 7200,
        )
        assert mp.age_seconds() >= 7100


class TestGetPrices:
    def test_unconfigured_returns_none_without_network(self):
        with patch("urllib.request.urlopen") as mock_open:
            assert mesh_oracle.get_prices() is None
            mock_open.assert_not_called()

    def test_parses_prices_and_sends_api_key(self, monkeypatch):
        monkeypatch.setenv("AITBC_PRICE_ORACLE_URL", "http://coordinator:8203")
        monkeypatch.setenv("AITBC_PRICE_ORACLE_API_KEY", "secret-key")
        seen = {}

        def fake_urlopen(req, timeout=None):
            seen["url"] = req.full_url
            seen["key"] = req.headers.get("X-api-key")
            return _FakeResp(_prices_payload())

        with patch("urllib.request.urlopen", side_effect=fake_urlopen):
            prices = mesh_oracle.get_prices()

        assert prices is not None
        assert prices["ETH/USD"].price == Decimal("3000")
        assert prices["ETH/EUR"].price == Decimal("2550")
        assert prices["AIT/USD"].price == Decimal("0.30")
        assert prices["AIT/USD"].source == "manual"
        assert seen["url"] == "http://coordinator:8203/v1/oracle/prices"
        assert seen["key"] == "secret-key"

    def test_no_api_key_sends_no_header(self, monkeypatch):
        monkeypatch.setenv("AITBC_PRICE_ORACLE_URL", "http://coordinator:8203")
        seen = {}

        def fake_urlopen(req, timeout=None):
            seen["key"] = req.headers.get("X-api-key")
            return _FakeResp(_prices_payload())

        with patch("urllib.request.urlopen", side_effect=fake_urlopen):
            mesh_oracle.get_prices()
        assert seen["key"] is None

    def test_snapshot_cached_within_ttl(self, monkeypatch):
        monkeypatch.setenv("AITBC_PRICE_ORACLE_URL", "http://coordinator:8203")
        monkeypatch.setenv("AITBC_PRICE_ORACLE_CACHE_TTL", "30")
        calls = []

        def fake_urlopen(req, timeout=None):
            calls.append(1)
            return _FakeResp(_prices_payload())

        with patch("urllib.request.urlopen", side_effect=fake_urlopen):
            first = mesh_oracle.get_prices()
            second = mesh_oracle.get_prices()
        assert first is second
        assert len(calls) == 1

    def test_cache_disabled_with_zero_ttl(self, monkeypatch):
        monkeypatch.setenv("AITBC_PRICE_ORACLE_URL", "http://coordinator:8203")
        monkeypatch.setenv("AITBC_PRICE_ORACLE_CACHE_TTL", "0")
        calls = []

        def fake_urlopen(req, timeout=None):
            calls.append(1)
            return _FakeResp(_prices_payload())

        with patch("urllib.request.urlopen", side_effect=fake_urlopen):
            mesh_oracle.get_prices()
            mesh_oracle.get_prices()
        assert len(calls) == 2

    def test_malformed_payload_returns_none(self, monkeypatch):
        monkeypatch.setenv("AITBC_PRICE_ORACLE_URL", "http://coordinator:8203")
        with patch("urllib.request.urlopen", return_value=_FakeResp({"unexpected": True})):
            assert mesh_oracle.get_prices() is None

    def test_unreachable_returns_none(self, monkeypatch):
        monkeypatch.setenv("AITBC_PRICE_ORACLE_URL", "http://coordinator:8203")
        with patch("urllib.request.urlopen", side_effect=OSError("connection refused")):
            assert mesh_oracle.get_prices() is None

    def test_unusable_entries_dropped(self, monkeypatch):
        monkeypatch.setenv("AITBC_PRICE_ORACLE_URL", "http://coordinator:8203")
        payload = _prices_payload()
        payload["prices"]["ETH/USD"]["price"] = "nan"
        payload["prices"]["ETH/EUR"]["price"] = "-5"
        payload["prices"]["BROKEN/USD"] = "not-a-dict"
        with patch("urllib.request.urlopen", return_value=_FakeResp(payload)):
            prices = mesh_oracle.get_prices()
        assert prices is not None
        assert "ETH/USD" not in prices
        assert "ETH/EUR" not in prices
        assert "BROKEN/USD" not in prices
        assert prices["AIT/USD"].price == Decimal("0.30")

    def test_iso_z_suffix_and_naive_timestamp_parse(self):
        assert mesh_oracle._parse_timestamp("2026-12-20T12:00:00Z") is not None
        assert mesh_oracle._parse_timestamp("2026-12-20T12:00:00+00:00") is not None
        assert mesh_oracle._parse_timestamp("not-a-date") is None
        assert mesh_oracle._parse_timestamp(None) is None
        assert mesh_oracle._parse_timestamp(12345) is None

    def test_old_manual_override_still_age_zero(self):
        # A fixture pinned hours ago must still answer — BRIDGE_PRICE_MAX_AGE
        # gates upstream feeds, never operator intent.
        old = (datetime.now(UTC) - timedelta(hours=5)).isoformat()
        mp = mesh_oracle._entry_to_mesh_price("AIT/USD", {"price": "0.30", "source": "manual", "timestamp": old})
        assert mp is not None
        assert mp.age_seconds() == 0.0
