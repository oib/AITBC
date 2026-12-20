"""#4937 pin: wallet bridge lanes price off the coordinator mesh oracle.

The player saw ``wallet bridge deposit`` estimate 11.45856 AIT while the
monitor paid 4.8 AIT for the same 0.002 ETH — estimate, sell quote and
payout resolved ETH/USD and AIT/USD through three different ladders. With
``AITBC_PRICE_ORACLE_URL`` set, ``price_api`` must serve the mesh snapshot
atomically (ETH/USD + ETH/EUR + AIT/USD together or not at all) so every
lane agrees; anything less falls back to the local env-pin ladder.
"""

from __future__ import annotations

import time
from decimal import Decimal

import pytest

from aitbc.oracles.mesh_oracle import MeshPrice
from wallet_app.bridge import price_api
from wallet_app.bridge.sell_escrow_settlement import compute_sell_quote


@pytest.fixture(autouse=True)
def _clean_price_env(monkeypatch: pytest.MonkeyPatch):
    for var in (
        "AIT_EUR_FIXED_PRICE",
        "AIT_USD_FIXED_PRICE",
        "AIT_USD_PRICE",
        "ETH_USD_FIXED_PRICE",
        "ETH_EUR_FIXED_PRICE",
        "BRIDGE_PRICE_MAX_AGE",
    ):
        monkeypatch.delenv(var, raising=False)


def _mesh_prices(ait_source: str = "manual", ait_age_seconds: float = 0.0) -> dict[str, MeshPrice]:
    now = time.time()
    return {
        "ETH/USD": MeshPrice("ETH/USD", Decimal("3000"), "aggregated", now - 5),
        "ETH/EUR": MeshPrice("ETH/EUR", Decimal("2550"), "aggregated", now - 5),
        "AIT/USD": MeshPrice("AIT/USD", Decimal("0.30"), ait_source, now - ait_age_seconds),
    }


def _stub_local_oracle_down(monkeypatch: pytest.MonkeyPatch):
    """Force the local oracle leg to 'no feed' so env pins answer."""

    class _DeadOracle:
        def get_price(self, base: str, quote: str = "USD"):
            return None

    monkeypatch.setattr("aitbc.oracles.price_oracle.get_price_oracle", lambda: _DeadOracle())


@pytest.mark.asyncio
async def test_estimate_sell_quote_and_rate_share_mesh_prices(monkeypatch: pytest.MonkeyPatch):
    """done_when: estimate, sell quote and rate use the same ETH/USD + AIT/USD."""
    monkeypatch.setattr("aitbc.oracles.mesh_oracle.get_prices", lambda *a, **k: _mesh_prices())
    # Divergent local pins must NOT leak in — the mesh snapshot is authoritative.
    monkeypatch.setenv("AIT_USD_FIXED_PRICE", "9.99")
    monkeypatch.setenv("ETH_USD_FIXED_PRICE", "1")

    estimate = await price_api.calculate_ait_amount(Decimal("0.002"))
    quote = await compute_sell_quote(Decimal("1"))
    rate = await price_api.get_exchange_rate()

    assert estimate == Decimal("0.002") * Decimal("3000") / Decimal("0.30")
    assert quote is not None
    assert quote["rate_eth_usd"] == Decimal("3000")
    assert quote["ait_usd"] == Decimal("0.30")
    assert rate["success"] is True
    assert rate["eth_usd"] == Decimal("3000")
    assert rate["ait_usd"] == Decimal("0.30")


@pytest.mark.asyncio
async def test_partial_mesh_falls_back_to_local_ladder(monkeypatch: pytest.MonkeyPatch):
    """A mesh snapshot missing AIT/USD must not mix with local prices."""
    prices = _mesh_prices()
    del prices["AIT/USD"]
    monkeypatch.setattr("aitbc.oracles.mesh_oracle.get_prices", lambda *a, **k: prices)
    _stub_local_oracle_down(monkeypatch)
    monkeypatch.setenv("ETH_USD_FIXED_PRICE", "3000")
    monkeypatch.setenv("ETH_EUR_FIXED_PRICE", "2550")
    monkeypatch.setenv("AIT_USD_FIXED_PRICE", "1.25")

    estimate = await price_api.calculate_ait_amount(Decimal("0.002"))

    # The player's verbatim reproduction: 0.002 * $3000 / $1.25 = 4.8 AIT.
    assert estimate == Decimal("4.8")


@pytest.mark.asyncio
async def test_stale_mesh_falls_back(monkeypatch: pytest.MonkeyPatch):
    """An aggregated mesh answer older than BRIDGE_PRICE_MAX_AGE is refused."""
    monkeypatch.setattr(
        "aitbc.oracles.mesh_oracle.get_prices",
        lambda *a, **k: _mesh_prices(ait_source="aggregated", ait_age_seconds=10 * 3600),
    )
    _stub_local_oracle_down(monkeypatch)
    monkeypatch.setenv("ETH_USD_FIXED_PRICE", "3000")
    monkeypatch.setenv("ETH_EUR_FIXED_PRICE", "2550")
    monkeypatch.setenv("AIT_USD_FIXED_PRICE", "1.25")

    estimate = await price_api.calculate_ait_amount(Decimal("0.002"))
    assert estimate == Decimal("4.8")


@pytest.mark.asyncio
async def test_mesh_unavailable_falls_back(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr("aitbc.oracles.mesh_oracle.get_prices", lambda *a, **k: None)
    _stub_local_oracle_down(monkeypatch)
    monkeypatch.setenv("ETH_USD_FIXED_PRICE", "3000")
    monkeypatch.setenv("ETH_EUR_FIXED_PRICE", "2550")
    monkeypatch.setenv("AIT_USD_FIXED_PRICE", "1.25")

    estimate = await price_api.calculate_ait_amount(Decimal("0.002"))
    assert estimate == Decimal("4.8")


@pytest.mark.asyncio
async def test_manual_override_never_stale(monkeypatch: pytest.MonkeyPatch):
    """A fixture pinned long ago still answers — operator intent, not a feed."""
    prices = _mesh_prices()
    prices["AIT/USD"] = MeshPrice("AIT/USD", Decimal("0.30"), "manual", time.time() - 5 * 3600)
    monkeypatch.setattr("aitbc.oracles.mesh_oracle.get_prices", lambda *a, **k: prices)
    monkeypatch.setenv("AIT_USD_FIXED_PRICE", "9.99")

    estimate = await price_api.calculate_ait_amount(Decimal("0.002"))
    assert estimate == Decimal("0.002") * Decimal("3000") / Decimal("0.30")


@pytest.mark.asyncio
async def test_calculate_eth_amount_carries_mesh_ait_usd(monkeypatch: pytest.MonkeyPatch):
    """Withdrawal-side estimate resolves the same AIT/USD as deposits."""
    monkeypatch.setattr("aitbc.oracles.mesh_oracle.get_prices", lambda *a, **k: _mesh_prices())
    monkeypatch.setenv("AIT_USD_FIXED_PRICE", "9.99")

    estimate = await price_api.calculate_eth_amount(Decimal("100"))

    assert estimate is not None
    assert estimate["ait_usd"] == Decimal("0.30")
    assert estimate["eth_usd"] == Decimal("3000")
