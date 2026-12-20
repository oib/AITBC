"""Pin for #4937: the monitor payout must price off the coordinator mesh
oracle when ``AITBC_PRICE_ORACLE_URL`` is configured.

The player saw the wallet estimate 11.45856 AIT while the monitor paid
4.8 AIT for the same 0.002 ETH inflow — estimate, sell quote and payout
resolved ETH/USD and AIT/USD through three different ladders. With the
mesh source configured, ``_fetch_fresh_prices`` must answer from the one
coordinator snapshot (atomic: both pairs present and fresh) and only fall
back to the local oracle ladder when the mesh answer is absent, partial
or stale.
"""

import os
import sys
import time
from decimal import Decimal
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from aitbc.oracles.mesh_oracle import MeshPrice  # noqa: E402
from bridge_monitor.main import BridgeMonitor  # noqa: E402


@pytest.fixture
def monitor(tmp_path, monkeypatch):
    db_path = str(tmp_path / "bridge_deposits.db")
    monkeypatch.setattr("bridge_monitor.storage.DATA_DIR", str(tmp_path))
    monkeypatch.setattr("bridge_monitor.storage.DB_PATH", db_path)
    monkeypatch.setenv("BRIDGE_ETH_ADDRESS", "0x" + "a" * 40)
    monkeypatch.setenv("GENESIS_WALLET_ADDRESS", "0x" + "b" * 40)
    monkeypatch.setenv("GENESIS_WALLET_PRIVATE_KEY", "0x" + "c" * 64)
    monkeypatch.setenv("BRIDGE_MIN_DEPOSIT_AIT", "1")
    monkeypatch.delenv("AITBC_PRICE_ORACLE_URL", raising=False)
    with patch("bridge_monitor.main.EthereumRPCClient"), patch("bridge_monitor.main.get_price_oracle"):
        m = BridgeMonitor()
    m._payout_wallet_balance = lambda: 10**15
    return m


def _mesh(ait_age_seconds: float = 0.0, ait_source: str = "manual", include_ait: bool = True):
    now = time.time()
    prices = {
        "ETH/USD": MeshPrice("ETH/USD", Decimal("3000"), "aggregated", now - 5),
    }
    if include_ait:
        prices["AIT/USD"] = MeshPrice("AIT/USD", Decimal("0.30"), ait_source, now - ait_age_seconds)
    return prices


def _oracle_prices(monitor, eth="3000", ait="0.30", age_seconds=60):
    from aitbc.oracles.price_oracle import PriceResult

    def _res(price):
        return PriceResult("X", "USD", Decimal(price), "test", time.time() - age_seconds)

    monitor.price_oracle.get_price = MagicMock(side_effect=lambda sym, q: _res(eth if sym == "ETH" else ait))


def test_mesh_prices_win_over_local_oracle(monitor, monkeypatch):
    """done_when arm: with the mesh configured the payout uses ITS pairs —
    the local oracle may disagree and must not leak in."""
    monkeypatch.setattr("aitbc.oracles.mesh_oracle.get_prices", lambda *a, **k: _mesh())
    _oracle_prices(monitor, eth="9999", ait="9.99")  # divergent local answers

    eth_usd, ait_usd = monitor._fetch_fresh_prices()

    assert eth_usd == Decimal("3000")
    assert ait_usd == Decimal("0.30")
    monitor.price_oracle.get_price.assert_not_called()


def test_partial_mesh_falls_back_to_local(monitor, monkeypatch):
    """A mesh snapshot missing AIT/USD must not mix with the local ladder."""
    monkeypatch.setattr("aitbc.oracles.mesh_oracle.get_prices", lambda *a, **k: _mesh(include_ait=False))
    _oracle_prices(monitor)

    eth_usd, ait_usd = monitor._fetch_fresh_prices()

    assert eth_usd == Decimal("3000")
    assert ait_usd == Decimal("0.30")
    monitor.price_oracle.get_price.assert_called()


def test_stale_mesh_falls_back(monitor, monkeypatch):
    monkeypatch.setattr(
        "aitbc.oracles.mesh_oracle.get_prices",
        lambda *a, **k: _mesh(ait_age_seconds=10 * 3600, ait_source="aggregated"),
    )
    _oracle_prices(monitor)

    eth_usd, ait_usd = monitor._fetch_fresh_prices()

    assert eth_usd == Decimal("3000")
    assert ait_usd == Decimal("0.30")


def test_mesh_unavailable_falls_back(monitor, monkeypatch):
    monkeypatch.setattr("aitbc.oracles.mesh_oracle.get_prices", lambda *a, **k: None)
    _oracle_prices(monitor, eth="2500", ait="0.25")

    eth_usd, ait_usd = monitor._fetch_fresh_prices()

    assert eth_usd == Decimal("2500")
    assert ait_usd == Decimal("0.25")


def test_manual_mesh_override_never_stale(monitor, monkeypatch):
    """An operator fixture pinned hours ago still prices the payout."""
    monkeypatch.setattr(
        "aitbc.oracles.mesh_oracle.get_prices",
        lambda *a, **k: _mesh(ait_age_seconds=5 * 3600, ait_source="manual"),
    )

    eth_usd, ait_usd = monitor._fetch_fresh_prices()

    assert eth_usd == Decimal("3000")
    assert ait_usd == Decimal("0.30")


def test_mesh_payout_matches_wallet_estimate_shape(monitor, monkeypatch):
    """The player's repro: 0.002 ETH at mesh prices pays the same AIT the
    wallet estimate computed off the same snapshot (20 AIT @ $3000/$0.30)."""
    monkeypatch.setattr("aitbc.oracles.mesh_oracle.get_prices", lambda *a, **k: _mesh())

    ait_amount = monitor.calculate_ait_amount(Decimal("0.002"))

    assert ait_amount == Decimal("0.002") * Decimal("3000") / Decimal("0.30")
