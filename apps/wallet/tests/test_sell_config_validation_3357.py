"""#3357: _sell_config cross-field validation gaps.

- ``SELL_TREASURY_ADDRESS == AIT_SELL_ESCROW`` is refused — an
  escrow→escrow orphan refund re-locks and refunds forever, burning the
  0.01 AIT sweep fee each cycle.
- ``SELL_LOCK_ORPHAN_BLOCKS`` must be >= the sell seal depth — a shorter
  orphan window refunds locks before the depth gate.
- ``BRIDGE_MAX_PAYOUT_FRACTION`` must be ``0 < f <= 1`` on both the sell
  and exchange lanes (one env var, one rule via ``_payout_fraction_env``).
- The dead ``ETH_WITHDRAW_MIN_RESERVE`` module constants in the deposit
  and withdraw monitors are gone — they parsed the env with no validation
  while the live lanes refused bad values, the inconsistency the audit
  named. The live rule is the shared ``_decimal_env`` (positive, finite).
"""

from __future__ import annotations

from pathlib import Path

import pytest
from eth_keys import keys as eth_keys

from wallet_app.bridge import bridge_monitor, bridge_withdraw_monitor as wdm, sell_escrow_monitor as sellmon

ESCROW = eth_keys.PrivateKey(bytes.fromhex("22" * 32)).public_key.to_checksum_address()
TREASURY = "0x" + "33" * 20


@pytest.fixture
def sell_env(monkeypatch: pytest.MonkeyPatch):
    for key in (
        "AIT_SELL_ESCROW",
        "SELL_ESCROW_WALLET_PATH",
        "SELL_ESCROW_CREDENTIAL_FILE",
        "SELL_TREASURY_ADDRESS",
        "CHAIN_ID",
        "SELL_LOCK_ORPHAN_BLOCKS",
        "SELL_SEAL_DEPTH",
        "BRIDGE_CONFIRMATIONS",
        "BRIDGE_MAX_PAYOUT_FRACTION",
        "ETH_WITHDRAW_MIN_RESERVE",
    ):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("AIT_SELL_ESCROW", ESCROW)
    monkeypatch.setenv("SELL_ESCROW_WALLET_PATH", "/tmp/escrow.json")
    monkeypatch.setenv("SELL_ESCROW_CREDENTIAL_FILE", "/tmp/cred")
    monkeypatch.setenv("SELL_TREASURY_ADDRESS", TREASURY)
    monkeypatch.setenv("CHAIN_ID", "ait-testnet")
    monkeypatch.setenv("SELL_ESCROW_ENABLED", "true")
    monkeypatch.setenv("BLOCKCHAIN_MODE", "hub")
    monkeypatch.setattr(wdm, "BRIDGE_ENABLED", True)


def _reason() -> str:
    enabled, reason = sellmon.sell_config_status()
    assert not enabled
    return reason


def test_treasury_equal_escrow_refused(sell_env, monkeypatch):
    monkeypatch.setenv("SELL_TREASURY_ADDRESS", ESCROW)
    assert "differ" in _reason()


def test_treasury_equal_escrow_case_insensitive(sell_env, monkeypatch):
    monkeypatch.setenv("SELL_TREASURY_ADDRESS", ESCROW.lower())
    assert "differ" in _reason()


def test_orphan_window_shorter_than_seal_depth_refused(sell_env, monkeypatch):
    monkeypatch.setenv("SELL_SEAL_DEPTH", "100")
    monkeypatch.setenv("SELL_LOCK_ORPHAN_BLOCKS", "50")
    reason = _reason()
    assert "ORPHAN_BLOCKS" in reason and "seal depth" in reason


def test_orphan_window_equal_to_seal_depth_ok(sell_env, monkeypatch):
    monkeypatch.setenv("SELL_SEAL_DEPTH", "10")
    monkeypatch.setenv("SELL_LOCK_ORPHAN_BLOCKS", "10")
    enabled, _ = sellmon.sell_config_status()
    assert enabled


def test_payout_fraction_above_one_refused(sell_env, monkeypatch):
    monkeypatch.setenv("BRIDGE_MAX_PAYOUT_FRACTION", "1.5")
    assert "BRIDGE_MAX_PAYOUT_FRACTION" in _reason()


def test_payout_fraction_one_boundary_ok(sell_env, monkeypatch):
    monkeypatch.setenv("BRIDGE_MAX_PAYOUT_FRACTION", "1")
    enabled, _ = sellmon.sell_config_status()
    assert enabled


def test_exchange_lane_shares_fraction_rule(sell_env, monkeypatch):
    """_exchange_config routes the same env through _payout_fraction_env."""
    from wallet_app.bridge import exchange_settlement_monitor as esmon

    monkeypatch.setenv("EXCHANGE_INTERNAL_API_KEY", "k")
    monkeypatch.setenv("EXCHANGE_DATABASE_URL", "sqlite:////tmp/x.db")
    monkeypatch.setenv("BRIDGE_MAX_PAYOUT_FRACTION", "2")
    with pytest.raises(ValueError, match="BRIDGE_MAX_PAYOUT_FRACTION"):
        esmon._exchange_config()


@pytest.mark.parametrize("bad", ["0", "-1", "NaN", "Infinity"])
def test_min_reserve_rule_shared_and_strict(sell_env, monkeypatch, bad):
    """ETH_WITHDRAW_MIN_RESERVE=0/-1/NaN/Inf disables nothing silently —
    the shared _decimal_env refuses all of them for sell and exchange."""
    monkeypatch.setenv("ETH_WITHDRAW_MIN_RESERVE", bad)
    assert "ETH_WITHDRAW_MIN_RESERVE" in _reason()


def test_min_reserve_constant_single_live_copy():
    """One min-reserve rule: the dead bridge_monitor copy stays gone and the
    surviving bridge_withdraw_monitor constant is the enforced one (#3331
    wired it into the release-lane float check after #3357's base)."""
    assert not hasattr(bridge_monitor, "ETH_WITHDRAW_MIN_RESERVE")
    assert "ETH_WITHDRAW_MIN_RESERVE" not in Path(bridge_monitor.__file__).read_text()
    src = Path(wdm.__file__).read_text()
    assert "ETH_WITHDRAW_MIN_RESERVE" in src
    assert "available - required < ETH_WITHDRAW_MIN_RESERVE" in src
