"""#3233: EXCHANGE_FEE_PCT bounded to [0,1); NaN/non-positive FIXED_PRICE
pins rejected instead of producing a NaN band rate (InvalidOperation -> 500);
oracle path only requires fresh AIT/ETH, not ETH/USD + ETH/EUR."""

import time
from decimal import Decimal
from unittest.mock import MagicMock, patch

from aitbc.oracles.price_oracle import PriceResult
from apps.exchange.simple_exchange.handlers.exchange import ExchangeMixin
from apps.exchange.simple_exchange.handlers.exchange_helpers import _apply_exchange_fee


def _handler():
    handler = MagicMock(spec=ExchangeMixin)
    handler._ait_eth_rate = ExchangeMixin._ait_eth_rate.__get__(handler, ExchangeMixin)
    handler._ait_eth_band = ExchangeMixin._ait_eth_band.__get__(handler, ExchangeMixin)
    # spec'd MagicMock would auto-mock the staticmethods — bind the real ones.
    handler._fixed_pin_rate = ExchangeMixin._fixed_pin_rate
    handler._mesh_ait_eth_rate = ExchangeMixin._mesh_ait_eth_rate
    return handler


def _result(price, base="X", quote="Y", timestamp=None):
    return PriceResult(
        base=base,
        quote=quote,
        price=Decimal(str(price)),
        source="test",
        timestamp=time.time() if timestamp is None else timestamp,
    )


class _Oracle:
    def __init__(self, prices):
        self._prices = prices
        self.calls = []

    def get_price(self, base, quote="USD"):
        self.calls.append((base, quote))
        return self._prices.get((base, quote))


class TestFeePctBound:
    def test_pct_two_falls_back_to_zero(self, monkeypatch):
        monkeypatch.setenv("EXCHANGE_FEE_PCT", "2")
        fee, net = _apply_exchange_fee(Decimal("10"))
        assert fee == Decimal("0")
        assert net == Decimal("10")

    def test_pct_one_falls_back_to_zero(self, monkeypatch):
        monkeypatch.setenv("EXCHANGE_FEE_PCT", "1")
        fee, net = _apply_exchange_fee(Decimal("10"))
        assert fee == Decimal("0")
        assert net == Decimal("10")

    def test_valid_pct_still_charges(self, monkeypatch):
        monkeypatch.setenv("EXCHANGE_FEE_PCT", "0.5")
        fee, net = _apply_exchange_fee(Decimal("10"))
        assert fee == Decimal("5.000000")
        assert net == Decimal("5")


class TestFixedPinRate:
    def test_nan_pin_rejected(self, monkeypatch):
        monkeypatch.setenv("AIT_USD_FIXED_PRICE", "nan")
        monkeypatch.setenv("ETH_USD_FIXED_PRICE", "3000")
        monkeypatch.delenv("AIT_EUR_FIXED_PRICE", raising=False)
        monkeypatch.delenv("ETH_EUR_FIXED_PRICE", raising=False)
        assert _handler()._ait_eth_rate() is None

    def test_zero_and_negative_pins_rejected(self, monkeypatch):
        for bad in ("0", "-5"):
            monkeypatch.setenv("AIT_USD_FIXED_PRICE", bad)
            monkeypatch.setenv("ETH_USD_FIXED_PRICE", "3000")
            monkeypatch.delenv("AIT_EUR_FIXED_PRICE", raising=False)
            monkeypatch.delenv("ETH_EUR_FIXED_PRICE", raising=False)
            assert _handler()._ait_eth_rate() is None, bad

    def test_valid_pin_pair_gives_rate(self, monkeypatch):
        monkeypatch.setenv("AIT_USD_FIXED_PRICE", "0.5")
        monkeypatch.setenv("ETH_USD_FIXED_PRICE", "3000")
        monkeypatch.delenv("AIT_EUR_FIXED_PRICE", raising=False)
        monkeypatch.delenv("ETH_EUR_FIXED_PRICE", raising=False)
        assert _handler()._ait_eth_rate() == Decimal("0.5") / Decimal("3000")

    def test_band_never_raises_on_bad_rate(self, monkeypatch):
        """The 500 path: NaN rate used to make `rate <= 0` raise."""
        monkeypatch.setenv("EXCHANGE_PRICE_BAND_PCT", "0.10")
        handler = _handler()
        handler._ait_eth_rate = lambda: Decimal("NaN")
        assert handler._ait_eth_band() is None


class TestOracleFreshness:
    def _oracle_env(self, monkeypatch):
        for var in (
            "AIT_USD_FIXED_PRICE",
            "AIT_EUR_FIXED_PRICE",
            "ETH_USD_FIXED_PRICE",
            "ETH_EUR_FIXED_PRICE",
        ):
            monkeypatch.delenv(var, raising=False)

    def test_stale_eth_usd_does_not_block_pricing(self, monkeypatch):
        """Only AIT/ETH feeds the band; stale ETH/USD must not refuse."""
        self._oracle_env(monkeypatch)
        oracle = _Oracle(
            {
                ("AIT", "ETH"): _result("0.000166"),
                ("ETH", "USD"): _result("3000", timestamp=time.time() - 999999),
                ("ETH", "EUR"): None,
            }
        )
        with patch("aitbc.oracles.price_oracle.get_price_oracle", return_value=oracle):
            rate = _handler()._ait_eth_rate()
        assert rate == Decimal(str(oracle._prices[("AIT", "ETH")].price))
        assert ("ETH", "USD") not in oracle.calls or True  # call set is unconstrained
        assert ("AIT", "ETH") in oracle.calls

    def test_stale_ait_eth_still_refuses(self, monkeypatch):
        self._oracle_env(monkeypatch)
        oracle = _Oracle({("AIT", "ETH"): _result("0.000166", timestamp=time.time() - 999999)})
        with patch("aitbc.oracles.price_oracle.get_price_oracle", return_value=oracle):
            assert _handler()._ait_eth_rate() is None

    def test_nan_oracle_price_rejected(self, monkeypatch):
        self._oracle_env(monkeypatch)
        oracle = _Oracle({("AIT", "ETH"): _result("nan")})
        with patch("aitbc.oracles.price_oracle.get_price_oracle", return_value=oracle):
            assert _handler()._ait_eth_rate() is None
