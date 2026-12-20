"""Pin for #4937: exchange pricing reads the coordinator mesh oracle.

The sell-quote band (``_ait_eth_rate``) and the public price tape
(``/exchange/price.json``, ``/v1/exchange/history``) must resolve AIT and
ETH prices from the same coordinator snapshot the wallet estimate, sell
quote and monitor payout use — the split that let the player's estimate,
quote and payout disagree ~2.4x. The mesh answer is atomic per consumer:
every pair it needs present and fresh, else the local ladder answers.
"""

import os
import sys
import time
from decimal import Decimal
from unittest.mock import MagicMock

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", ".."))

from aitbc.oracles.mesh_oracle import MeshPrice  # noqa: E402
from apps.exchange.simple_exchange.handlers.exchange import ExchangeMixin  # noqa: E402
from apps.exchange.simple_exchange.handlers.exchange_orders import ExchangeOrdersMixin  # noqa: E402


@pytest.fixture(autouse=True)
def _clean_price_env(monkeypatch: pytest.MonkeyPatch):
    for var in (
        "AIT_EUR_FIXED_PRICE",
        "AIT_USD_FIXED_PRICE",
        "ETH_USD_FIXED_PRICE",
        "ETH_EUR_FIXED_PRICE",
        "BRIDGE_PRICE_MAX_AGE",
        "AITBC_PRICE_ORACLE_URL",
    ):
        monkeypatch.delenv(var, raising=False)


def _mesh(include_eur: bool = True, ait_source: str = "manual", ait_age: float = 0.0):
    now = time.time()
    prices = {
        "ETH/USD": MeshPrice("ETH/USD", Decimal("3000"), "aggregated", now - 5),
        "AIT/USD": MeshPrice("AIT/USD", Decimal("0.30"), ait_source, now - ait_age),
    }
    if include_eur:
        prices["ETH/EUR"] = MeshPrice("ETH/EUR", Decimal("2550"), "aggregated", now - 5)
    return prices


def _handler():
    handler = MagicMock(spec=ExchangeMixin)
    handler.send_json_response = MagicMock()
    handler.send_error = MagicMock()
    return handler


def _bind(handler, name):
    return getattr(ExchangeMixin, name).__get__(handler, ExchangeMixin)


def _orders():
    """Bare mixin instance — real ``_ait_eth_rate``/``_mesh_ait_eth_rate``
    binding (a spec'd MagicMock would stub the mesh helper itself)."""
    return ExchangeOrdersMixin()


class _DeadOracle:
    def get_price(self, base, quote="USD"):
        return None


# ---------------------------------------------------------------------------
# _ait_eth_rate — the order-band reference rate
# ---------------------------------------------------------------------------


def test_mesh_rate_wins_over_divergent_pins(monkeypatch):
    """done_when arm: band prices off the mesh even when local pins disagree."""
    monkeypatch.setattr("aitbc.oracles.mesh_oracle.get_prices", lambda *a, **k: _mesh())
    monkeypatch.setenv("AIT_USD_FIXED_PRICE", "0.28")
    monkeypatch.setenv("ETH_USD_FIXED_PRICE", "3000")

    rate = _orders()._ait_eth_rate()

    assert rate == Decimal("0.30") / Decimal("3000")


def test_partial_mesh_falls_back_to_pins(monkeypatch):
    """Mesh missing AIT/USD must not mix — the local pin pair answers whole."""
    prices = _mesh()
    del prices["AIT/USD"]
    monkeypatch.setattr("aitbc.oracles.mesh_oracle.get_prices", lambda *a, **k: prices)
    monkeypatch.setenv("AIT_USD_FIXED_PRICE", "0.28")
    monkeypatch.setenv("ETH_USD_FIXED_PRICE", "3000")

    rate = _orders()._ait_eth_rate()

    assert rate == Decimal("0.28") / Decimal("3000")


def test_stale_mesh_falls_back_to_pins(monkeypatch):
    monkeypatch.setattr(
        "aitbc.oracles.mesh_oracle.get_prices",
        lambda *a, **k: _mesh(ait_source="aggregated", ait_age=10 * 3600),
    )
    monkeypatch.setenv("AIT_USD_FIXED_PRICE", "0.28")
    monkeypatch.setenv("ETH_USD_FIXED_PRICE", "3000")

    rate = _orders()._ait_eth_rate()

    assert rate == Decimal("0.28") / Decimal("3000")


def test_mesh_unavailable_falls_back_to_pins(monkeypatch):
    monkeypatch.setattr("aitbc.oracles.mesh_oracle.get_prices", lambda *a, **k: None)
    monkeypatch.setenv("AIT_USD_FIXED_PRICE", "0.28")
    monkeypatch.setenv("ETH_USD_FIXED_PRICE", "3000")

    rate = _orders()._ait_eth_rate()

    assert rate == Decimal("0.28") / Decimal("3000")


def test_manual_mesh_override_never_stale(monkeypatch):
    monkeypatch.setattr(
        "aitbc.oracles.mesh_oracle.get_prices",
        lambda *a, **k: _mesh(ait_source="manual", ait_age=5 * 3600),
    )

    rate = _orders()._ait_eth_rate()

    assert rate == Decimal("0.30") / Decimal("3000")


# ---------------------------------------------------------------------------
# Public price tape — /exchange/price.json + /v1/exchange/history
# ---------------------------------------------------------------------------


def test_price_json_serves_mesh_snapshot(monkeypatch):
    """The tape reports the mesh pairs; cross rates derive from the SAME
    snapshot — AIT/EUR = AIT/USD * ETH/EUR / ETH/USD, AIT/ETH = AIT/USD / ETH/USD."""
    monkeypatch.setattr("aitbc.oracles.mesh_oracle.get_prices", lambda *a, **k: _mesh())
    handler = _handler()

    _bind(handler, "handle_exchange_price_json")()

    body = handler.send_json_response.call_args[0][0]
    assert body["price_usd"] == Decimal("0.30")
    assert body["price_eur"] == Decimal("0.30") * Decimal("2550") / Decimal("3000")
    assert body["price_eth"] == Decimal("0.30") / Decimal("3000")
    assert body["eth_eur"] == Decimal("2550")
    assert body["source"] == "mesh"


def test_history_current_block_serves_mesh_prices(monkeypatch):
    monkeypatch.setattr("aitbc.oracles.mesh_oracle.get_prices", lambda *a, **k: _mesh())
    handler = _handler()

    _bind(handler, "handle_exchange_history")(None)

    body = handler.send_json_response.call_args[0][0]
    assert body["success"] is True
    current = body["current"]
    assert current["eth_usd"] == Decimal("3000")
    assert current["ait_usd"] == Decimal("0.30")
    assert current["eth_eur"] == Decimal("2550")
    assert current["ait_eur"] == Decimal("0.30") * Decimal("2550") / Decimal("3000")
    assert current["eth_ait_rate_usd"] == Decimal("3000") / Decimal("0.30")


def test_price_json_mesh_partial_falls_back(monkeypatch):
    """Mesh missing ETH/EUR → the whole display path uses the local oracle."""
    monkeypatch.setattr("aitbc.oracles.mesh_oracle.get_prices", lambda *a, **k: _mesh(include_eur=False))
    oracle = _DeadOracle()
    monkeypatch.setattr("aitbc.oracles.price_oracle.get_price_oracle", lambda: oracle)
    handler = _handler()

    _bind(handler, "handle_exchange_price_json")()

    # Dead oracle → 503, proving the mesh partial answer was refused whole.
    assert handler.send_json_response.call_args.kwargs.get("status") == 503
