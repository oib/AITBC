"""#3315 pin: bridge money knobs must parse finite/positive/range-checked.

price_api used bare ``Decimal(os.getenv(...))`` for the AIT/ETH price pins
and ``BRIDGE_FEE_RATE``: ``Decimal("nan")`` crashes routes on comparison,
``Decimal("inf")`` prices deposits at 0 AIT / withdrawals at infinite ETH,
``0`` divides by zero in the rate math, a negative fee rate pays out more
ETH than the AIT taken in, ``BRIDGE_PRICE_MAX_AGE=nan`` silently disabled
the stale-feed gate (every ``age > nan`` is False), and a USD-only
``ETH_USD_FIXED_PRICE`` pin silently set ETH/EUR = ETH/USD.

These tests pin the shared ``decimal_env``/``price_pin_env`` parsers and
their call sites.
"""

from __future__ import annotations

from decimal import Decimal

import pytest

from wallet_app.bridge import price_api
from wallet_app.bridge.price_api import (
    _ait_usd_price,
    _bridge_fee_rate,
    _bridge_price_max_age,
    decimal_env,
    price_pin_env,
)


@pytest.fixture(autouse=True)
def _clean_price_env(monkeypatch: pytest.MonkeyPatch):
    for var in (
        "AIT_EUR_FIXED_PRICE",
        "AIT_USD_FIXED_PRICE",
        "AIT_USD_PRICE",
        "ETH_USD_FIXED_PRICE",
        "ETH_EUR_FIXED_PRICE",
        "BRIDGE_FEE_RATE",
        "MIN_AIT_WITHDRAW",
        "BRIDGE_PRICE_MAX_AGE",
    ):
        monkeypatch.delenv(var, raising=False)


class TestDecimalEnv:
    def test_unset_returns_default(self):
        assert decimal_env("BRIDGE_FEE_RATE", "0.005") == Decimal("0.005")

    def test_valid_value_returned(self, monkeypatch):
        monkeypatch.setenv("BRIDGE_FEE_RATE", "0.01")
        assert decimal_env("BRIDGE_FEE_RATE", "0.005") == Decimal("0.01")

    @pytest.mark.parametrize("bad", ["nan", "NaN", "inf", "-inf", "Infinity", "abc", ""])
    def test_bad_values_fall_back_to_default(self, monkeypatch, bad):
        monkeypatch.setenv("BRIDGE_FEE_RATE", bad)
        assert decimal_env("BRIDGE_FEE_RATE", "0.005") == Decimal("0.005")

    @pytest.mark.parametrize("bad", ["-0.1", "1.5"])
    def test_out_of_range_falls_back(self, monkeypatch, bad):
        monkeypatch.setenv("BRIDGE_FEE_RATE", bad)
        assert decimal_env("BRIDGE_FEE_RATE", "0.005", minimum=Decimal("0"), maximum=Decimal("1")) == Decimal("0.005")

    def test_boundary_values_accepted(self, monkeypatch):
        monkeypatch.setenv("BRIDGE_FEE_RATE", "0")
        assert decimal_env("BRIDGE_FEE_RATE", "0.005", minimum=Decimal("0"), maximum=Decimal("1")) == Decimal("0")


class TestPricePinEnv:
    def test_unset_returns_none(self):
        assert price_pin_env("AIT_USD_FIXED_PRICE") is None

    @pytest.mark.parametrize("bad", ["nan", "inf", "-inf", "0", "-5", "abc"])
    def test_bad_values_return_none(self, monkeypatch, bad):
        monkeypatch.setenv("AIT_USD_FIXED_PRICE", bad)
        assert price_pin_env("AIT_USD_FIXED_PRICE") is None

    def test_valid_value_returned(self, monkeypatch):
        monkeypatch.setenv("AIT_USD_FIXED_PRICE", "0.42")
        assert price_pin_env("AIT_USD_FIXED_PRICE") == Decimal("0.42")


class TestPriceResolution:
    def test_nan_eur_fixed_does_not_crash_or_anchor(self, monkeypatch):
        monkeypatch.setenv("AIT_EUR_FIXED_PRICE", "nan")
        monkeypatch.setenv("AIT_USD_FIXED_PRICE", "0.30")
        # nan pin is ignored; the USD pin resolves instead of InvalidOperation.
        assert _ait_usd_price(Decimal("3000"), Decimal("2800")) == Decimal("0.30")

    def test_inf_usd_fixed_falls_through_to_reference(self, monkeypatch):
        monkeypatch.setenv("AIT_USD_FIXED_PRICE", "inf")
        result = _ait_usd_price(Decimal("3000"), Decimal("2800"))
        assert result == price_api.AIT_REFERENCE_PRICE_EUR * Decimal("3000") / Decimal("2800")

    def test_zero_eur_fixed_falls_through(self, monkeypatch):
        monkeypatch.setenv("AIT_EUR_FIXED_PRICE", "0")
        monkeypatch.setenv("AIT_USD_PRICE", "0.25")
        assert _ait_usd_price(Decimal("3000"), Decimal("2800")) == Decimal("0.25")


class TestEthFixedPins:
    @pytest.mark.asyncio
    async def test_usd_only_pin_refuses_instead_of_eur_eq_usd(self, monkeypatch):
        """USD-only ETH_USD_FIXED_PRICE must NOT silently set ETH/EUR = ETH/USD."""
        monkeypatch.setenv("ETH_USD_FIXED_PRICE", "3000")
        monkeypatch.setattr(
            "aitbc.oracles.price_oracle.get_price_oracle",
            lambda: type("O", (), {"get_price": lambda self, b, q: None})(),
        )
        assert await price_api.get_eth_prices() is None
        assert await price_api.get_eth_prices_meta() is None

    @pytest.mark.asyncio
    async def test_both_pins_required_and_validated(self, monkeypatch):
        monkeypatch.setenv("ETH_USD_FIXED_PRICE", "3000")
        monkeypatch.setenv("ETH_EUR_FIXED_PRICE", "2800")
        monkeypatch.setattr(
            "aitbc.oracles.price_oracle.get_price_oracle",
            lambda: type("O", (), {"get_price": lambda self, b, q: None})(),
        )
        prices = await price_api.get_eth_prices()
        assert prices == {"usd": Decimal("3000"), "eur": Decimal("2800")}
        meta = await price_api.get_eth_prices_meta()
        assert meta is not None and meta["feed_source"] == "env"

    @pytest.mark.asyncio
    async def test_nan_pin_refused(self, monkeypatch):
        monkeypatch.setenv("ETH_USD_FIXED_PRICE", "nan")
        monkeypatch.setenv("ETH_EUR_FIXED_PRICE", "2800")
        monkeypatch.setattr(
            "aitbc.oracles.price_oracle.get_price_oracle",
            lambda: type("O", (), {"get_price": lambda self, b, q: None})(),
        )
        assert await price_api.get_eth_prices() is None


class TestMoneyKnobs:
    def test_fee_rate_nan_and_negative_fall_back(self, monkeypatch):
        for bad in ("nan", "-0.5", "2"):
            monkeypatch.setenv("BRIDGE_FEE_RATE", bad)
            assert _bridge_fee_rate() == Decimal("0.005")

    def test_fee_rate_zero_accepted(self, monkeypatch):
        monkeypatch.setenv("BRIDGE_FEE_RATE", "0")
        assert _bridge_fee_rate() == Decimal("0")

    def test_price_max_age_nan_falls_back(self, monkeypatch):
        for bad in ("nan", "inf", "0", "-1"):
            monkeypatch.setenv("BRIDGE_PRICE_MAX_AGE", bad)
            assert _bridge_price_max_age() == 7200.0

    def test_price_max_age_valid(self, monkeypatch):
        monkeypatch.setenv("BRIDGE_PRICE_MAX_AGE", "60")
        assert _bridge_price_max_age() == 60.0

    @pytest.mark.asyncio
    async def test_negative_fee_cannot_overpay(self, monkeypatch):
        """BRIDGE_FEE_RATE=-1 used to make net_ait > gross_ait."""
        monkeypatch.setenv("BRIDGE_FEE_RATE", "-1")

        async def _fake_prices():
            return {"usd": Decimal("3000"), "eur": Decimal("2800")}

        monkeypatch.setattr(price_api, "get_eth_prices", _fake_prices)
        estimate = await price_api.calculate_eth_amount(Decimal("10"))
        assert estimate is not None
        assert estimate["net_ait"] < estimate["gross_ait"]
        assert estimate["fee_ait"] > 0
