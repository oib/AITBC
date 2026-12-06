"""Pins for #3339 — withdraw-lane env validation, safe parsing, chainId check.

The withdraw monitor used to parse int()/Decimal() env at import (a bad
BRIDGE_WITHDRAW_POLL_INTERVAL took down the whole wallet service), accepted
non-positive depth/gas gates and NaN minimums, defaulted
BRIDGE_WITHDRAW_ENABLED=true while the exchange defaults false, and never
compared eth_chainId with ETH_NETWORK. Parsing/validation now lives in
bridge_withdraw_config; the monitor validates at startup and every poll.
"""

import asyncio
import os
import subprocess
import sys
from decimal import Decimal
from pathlib import Path

import pytest

from wallet_app.bridge import bridge_withdraw_config as wcfg
from wallet_app.bridge import bridge_withdraw_monitor as wdm

_ENV_VARS = [
    "BRIDGE_ENABLED",
    "BRIDGE_WITHDRAW_ENABLED",
    "BRIDGE_WITHDRAW_POLL_INTERVAL",
    "MIN_AIT_WITHDRAW",
    "ETH_WITHDRAW_GAS",
    "ETH_WITHDRAW_GAS_MARGIN",
    "ETH_WITHDRAW_GAS_MAX",
    "ETH_RELEASE_ABSENCE_GRACE_SECONDS",
    "ETH_WITHDRAW_MIN_RESERVE",
    "BRIDGE_RELEASE_CONFIRMATIONS",
    "BRIDGE_WITHDRAW_SEAL_DEPTH",
    "BRIDGE_CONFIRMATIONS",
    "ETH_NETWORK",
    "BRIDGE_WITHDRAW_MAX_ETH_PER_TX",
    "BRIDGE_WITHDRAW_MAX_ETH_PER_DAY",
    "BRIDGE_MAX_PAYOUT_FRACTION",
]


@pytest.fixture
def clean_env(monkeypatch: pytest.MonkeyPatch):
    """No withdraw env set — wcfg parsers read os.environ directly."""
    for name in _ENV_VARS:
        monkeypatch.delenv(name, raising=False)
    yield


@pytest.fixture
def wdm_env_restore():
    """Restore wdm's env-derived constants after a test mutates them."""
    saved = {k: wdm.__dict__[k] for k in wcfg.withdraw_env()}
    yield
    wdm.__dict__.update(saved)


class TestImportTimeSafety:
    """A malformed env must not crash the module import (#3339 part 3)."""

    def test_import_survives_bad_numeric_env(self):
        env = dict(os.environ)
        env.pop("BRIDGE_WITHDRAW_ENABLED", None)
        env["PYTHONPATH"] = os.pathsep.join(sys.path)
        env.update(
            {
                "BRIDGE_WITHDRAW_POLL_INTERVAL": "not-an-int",
                "MIN_AIT_WITHDRAW": "nan",
                "ETH_WITHDRAW_GAS_MARGIN": "0",
                "ETH_WITHDRAW_GAS_MAX": "-5",
                "BRIDGE_WITHDRAW_SEAL_DEPTH": "0",
                "BRIDGE_RELEASE_CONFIRMATIONS": "abc",
            }
        )
        repo_root = Path(__file__).resolve().parents[3]
        proc = subprocess.run(
            [
                sys.executable,
                "-c",
                "import wallet_app.bridge.bridge_withdraw_monitor as m; "
                "print('IMPORT_OK', m.WITHDRAW_ENABLED, m.WITHDRAW_POLL_INTERVAL, m.MIN_AIT_WITHDRAW)",
            ],
            env=env,
            cwd=repo_root,
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert proc.returncode == 0, proc.stderr
        # Bad values fall back to documented defaults; enable flag defaults off.
        assert "IMPORT_OK False 30 0.01" in proc.stdout


class TestWithdrawEnv:
    def test_defaults(self, clean_env):
        env = wcfg.withdraw_env()
        assert env["WITHDRAW_POLL_INTERVAL"] == 30
        assert env["MIN_AIT_WITHDRAW"] == Decimal("0.01")
        assert env["ETH_WITHDRAW_GAS_MARGIN"] == Decimal("1.25")
        assert env["ETH_WITHDRAW_GAS_MAX"] == 300000
        assert env["ETH_RELEASE_ABSENCE_GRACE_SECONDS"] == 600
        assert env["ETH_WITHDRAW_MIN_RESERVE"] == Decimal("0.005")
        assert env["ETH_RELEASE_CONFIRMATIONS"] == 3
        assert env["WITHDRAW_SEAL_DEPTH"] == 3
        # #4232: the #3331 payout caps ride the same validated path.
        assert env["WITHDRAW_MAX_ETH_PER_TX"] == Decimal("0.05")
        assert env["WITHDRAW_MAX_ETH_PER_DAY"] == Decimal("0.5")
        assert env["WITHDRAW_MAX_PAYOUT_FRACTION"] == Decimal("0.5")

    @pytest.mark.parametrize(
        ("env", "key", "value", "expected"),
        [
            ("BRIDGE_WITHDRAW_POLL_INTERVAL", "WITHDRAW_POLL_INTERVAL", "abc", 30),
            ("BRIDGE_WITHDRAW_POLL_INTERVAL", "WITHDRAW_POLL_INTERVAL", "0", 30),
            ("MIN_AIT_WITHDRAW", "MIN_AIT_WITHDRAW", "nan", Decimal("0.01")),
            ("MIN_AIT_WITHDRAW", "MIN_AIT_WITHDRAW", "-0.5", Decimal("0.01")),
            ("MIN_AIT_WITHDRAW", "MIN_AIT_WITHDRAW", "inf", Decimal("0.01")),
            ("ETH_WITHDRAW_GAS_MARGIN", "ETH_WITHDRAW_GAS_MARGIN", "0", Decimal("1.25")),
            ("ETH_WITHDRAW_GAS_MAX", "ETH_WITHDRAW_GAS_MAX", "-1", 300000),
            ("ETH_RELEASE_ABSENCE_GRACE_SECONDS", "ETH_RELEASE_ABSENCE_GRACE_SECONDS", "x", 600),
            ("ETH_WITHDRAW_MIN_RESERVE", "ETH_WITHDRAW_MIN_RESERVE", "NaN", Decimal("0.005")),
            ("BRIDGE_WITHDRAW_SEAL_DEPTH", "WITHDRAW_SEAL_DEPTH", "0", 3),
            ("BRIDGE_RELEASE_CONFIRMATIONS", "ETH_RELEASE_CONFIRMATIONS", "-2", 3),
            # #4232: the payout caps — comma typo, non-finite, non-positive,
            # and a fraction above 1 (which would silently disable the gate).
            ("BRIDGE_WITHDRAW_MAX_ETH_PER_TX", "WITHDRAW_MAX_ETH_PER_TX", "0,05", Decimal("0.05")),
            ("BRIDGE_WITHDRAW_MAX_ETH_PER_TX", "WITHDRAW_MAX_ETH_PER_TX", "inf", Decimal("0.05")),
            ("BRIDGE_WITHDRAW_MAX_ETH_PER_TX", "WITHDRAW_MAX_ETH_PER_TX", "-1", Decimal("0.05")),
            ("BRIDGE_WITHDRAW_MAX_ETH_PER_DAY", "WITHDRAW_MAX_ETH_PER_DAY", "NaN", Decimal("0.5")),
            ("BRIDGE_WITHDRAW_MAX_ETH_PER_DAY", "WITHDRAW_MAX_ETH_PER_DAY", "0", Decimal("0.5")),
            ("BRIDGE_MAX_PAYOUT_FRACTION", "WITHDRAW_MAX_PAYOUT_FRACTION", "5", Decimal("0.5")),
            ("BRIDGE_MAX_PAYOUT_FRACTION", "WITHDRAW_MAX_PAYOUT_FRACTION", "0", Decimal("0.5")),
            ("BRIDGE_MAX_PAYOUT_FRACTION", "WITHDRAW_MAX_PAYOUT_FRACTION", "-0.5", Decimal("0.5")),
        ],
    )
    def test_non_strict_returns_default_on_bad_value(self, clean_env, monkeypatch, env, key, value, expected):
        monkeypatch.setenv(env, value)
        assert wcfg.withdraw_env()[key] == expected

    def test_strict_raises_on_bad_value(self, clean_env, monkeypatch):
        monkeypatch.setenv("BRIDGE_WITHDRAW_POLL_INTERVAL", "abc")
        with pytest.raises(wcfg.WithdrawEnvError):
            wcfg.withdraw_env(strict=True)

    def test_confirmations_fallback_chain(self, clean_env, monkeypatch):
        monkeypatch.setenv("BRIDGE_CONFIRMATIONS", "7")
        env = wcfg.withdraw_env()
        assert env["WITHDRAW_SEAL_DEPTH"] == 7
        assert env["ETH_RELEASE_CONFIRMATIONS"] == 7
        monkeypatch.setenv("BRIDGE_WITHDRAW_SEAL_DEPTH", "9")
        monkeypatch.setenv("BRIDGE_RELEASE_CONFIRMATIONS", "4")
        env = wcfg.withdraw_env()
        assert env["WITHDRAW_SEAL_DEPTH"] == 9
        assert env["ETH_RELEASE_CONFIRMATIONS"] == 4


class TestValidateWithdrawEnv:
    def test_clean_env_passes(self, clean_env):
        wcfg.validate_withdraw_env()

    @pytest.mark.parametrize(
        ("env", "value"),
        [
            ("BRIDGE_WITHDRAW_POLL_INTERVAL", "abc"),
            ("BRIDGE_WITHDRAW_POLL_INTERVAL", "0"),
            ("MIN_AIT_WITHDRAW", "nan"),
            ("MIN_AIT_WITHDRAW", "-1"),
            ("ETH_WITHDRAW_GAS_MARGIN", "0"),
            ("ETH_WITHDRAW_GAS_MAX", "0"),
            ("ETH_RELEASE_ABSENCE_GRACE_SECONDS", "-3"),
            ("ETH_WITHDRAW_MIN_RESERVE", "inf"),
            ("BRIDGE_WITHDRAW_SEAL_DEPTH", "0"),
            ("BRIDGE_RELEASE_CONFIRMATIONS", "x"),
            ("BRIDGE_CONFIRMATIONS", "0"),
            ("ETH_WITHDRAW_GAS", "notanint"),
            ("ETH_WITHDRAW_GAS", "0"),
            ("ETH_WITHDRAW_GAS", "999999999"),
            ("ETH_NETWORK", "bogusnet"),
            ("ETH_NETWORK", "0"),
            # #4232: same bad values must fail the lane, not slip through.
            ("BRIDGE_WITHDRAW_MAX_ETH_PER_TX", "0,05"),
            ("BRIDGE_WITHDRAW_MAX_ETH_PER_TX", "Infinity"),
            ("BRIDGE_WITHDRAW_MAX_ETH_PER_TX", "-1"),
            ("BRIDGE_WITHDRAW_MAX_ETH_PER_DAY", "NaN"),
            ("BRIDGE_MAX_PAYOUT_FRACTION", "5"),
            ("BRIDGE_MAX_PAYOUT_FRACTION", "0"),
        ],
    )
    def test_each_bad_value_refused(self, clean_env, monkeypatch, env, value):
        monkeypatch.setenv(env, value)
        with pytest.raises(wcfg.WithdrawEnvError):
            wcfg.validate_withdraw_env()

    def test_gas_override_within_cap_passes(self, clean_env, monkeypatch):
        monkeypatch.setenv("ETH_WITHDRAW_GAS", "250000")
        wcfg.validate_withdraw_env()

    def test_numeric_and_named_networks_pass(self, clean_env, monkeypatch):
        for network in ("sepolia", "mainnet", "11155111", "1"):
            monkeypatch.setenv("ETH_NETWORK", network)
            wcfg.validate_withdraw_env()


class TestEnableFlag:
    """#3339: BRIDGE_WITHDRAW_ENABLED matches the exchange — default off,
    1/true/yes parsing."""

    @pytest.mark.parametrize(
        ("raw", "expected"),
        [("1", True), ("true", True), ("YES", True), ("0", False), ("no", False), ("", False)],
    )
    def test_env_flag_parsing(self, monkeypatch, raw, expected):
        monkeypatch.setenv("BRIDGE_WITHDRAW_ENABLED", raw)
        assert wcfg._env_flag("BRIDGE_WITHDRAW_ENABLED") is expected

    def test_default_is_disabled(self, clean_env):
        assert wcfg._env_flag("BRIDGE_WITHDRAW_ENABLED") is False


class TestEthChainId:
    def test_named_and_numeric_networks(self, clean_env, monkeypatch):
        for network, expected in (("sepolia", 11155111), ("mainnet", 1), ("11155111", 11155111)):
            monkeypatch.setattr(wdm, "ETH_NETWORK", network)
            assert wdm._eth_chain_id() == expected

    @pytest.mark.parametrize("network", ["bogusnet", "0", "-1"])
    def test_unknown_network_refuses(self, clean_env, monkeypatch, network):
        monkeypatch.setattr(wdm, "ETH_NETWORK", network)
        with pytest.raises(wcfg.WithdrawEnvError):
            wdm._eth_chain_id()


class TestReloadWithdrawEnv:
    def test_refreshes_constants(self, clean_env, monkeypatch, wdm_env_restore):
        monkeypatch.setenv("BRIDGE_WITHDRAW_POLL_INTERVAL", "7")
        wdm._reload_withdraw_env()
        assert wdm.WITHDRAW_POLL_INTERVAL == 7

    def test_rejects_bad_env(self, clean_env, monkeypatch, wdm_env_restore):
        monkeypatch.setenv("MIN_AIT_WITHDRAW", "nan")
        with pytest.raises(wcfg.WithdrawEnvError):
            wdm._reload_withdraw_env()

    def test_refreshes_payout_caps(self, clean_env, monkeypatch, wdm_env_restore):
        """#4232/#4233: the caps are withdraw_env keys, so the admin
        --env-file reload updates them like every other knob."""
        monkeypatch.setenv("BRIDGE_WITHDRAW_MAX_ETH_PER_TX", "0.02")
        monkeypatch.setenv("BRIDGE_MAX_PAYOUT_FRACTION", "0.25")
        wdm._reload_withdraw_env()
        assert wdm.WITHDRAW_MAX_ETH_PER_TX == Decimal("0.02")
        assert wdm.WITHDRAW_MAX_PAYOUT_FRACTION == Decimal("0.25")


class TestStartupGates:
    async def test_poll_skips_on_invalid_env(self, clean_env, monkeypatch):
        monkeypatch.setenv("BLOCKCHAIN_MODE", "hub")  # #3336 role gate precedes env validation
        monkeypatch.setattr(wdm, "BRIDGE_ENABLED", True)
        monkeypatch.setattr(wdm, "WITHDRAW_ENABLED", True)
        monkeypatch.setattr(wdm, "ETH_WALLET_ADDRESS", "0x" + "11" * 20)
        monkeypatch.setenv("BRIDGE_WITHDRAW_POLL_INTERVAL", "abc")
        summary = await wdm.poll_withdrawals_once()
        assert summary["skipped"] is True
        assert "invalid env" in summary["reason"]

    async def test_loop_refuses_on_invalid_env(self, clean_env, monkeypatch):
        monkeypatch.setenv("BLOCKCHAIN_MODE", "hub")  # #3336 role gate precedes env validation
        monkeypatch.setattr(wdm, "BRIDGE_ENABLED", True)
        monkeypatch.setattr(wdm, "WITHDRAW_ENABLED", True)
        monkeypatch.setattr(wdm, "ETH_WALLET_ADDRESS", "0x" + "11" * 20)
        monkeypatch.setenv("MIN_AIT_WITHDRAW", "nan")
        # Returns immediately instead of entering the poll loop.
        await asyncio.wait_for(wdm.withdrawal_monitor_loop(), timeout=10)

    async def test_loop_refuses_on_chain_mismatch(self, clean_env, monkeypatch):
        monkeypatch.setenv("BLOCKCHAIN_MODE", "hub")  # #3336 role gate precedes env validation
        monkeypatch.setattr(wdm, "BRIDGE_ENABLED", True)
        monkeypatch.setattr(wdm, "WITHDRAW_ENABLED", True)
        monkeypatch.setattr(wdm, "ETH_WALLET_ADDRESS", "0x" + "11" * 20)
        monkeypatch.setattr(wdm, "ETH_NETWORK", "sepolia")
        monkeypatch.setattr(wdm, "_ensure_db", lambda: None)

        async def fake_rpc(method, params):
            assert method == "eth_chainId"
            return "0x1"  # mainnet while ETH_NETWORK=sepolia

        monkeypatch.setattr(wdm, "_eth_rpc", fake_rpc)
        await asyncio.wait_for(wdm.withdrawal_monitor_loop(), timeout=10)


class TestVerifyConfiguredChain:
    async def test_match_returns_none(self):
        async def fake_rpc(method, params):
            return "0xaa36a7"  # 11155111

        assert await wcfg.verify_configured_chain(fake_rpc, 11155111, "sepolia") is None

    async def test_mismatch_returns_reason(self):
        async def fake_rpc(method, params):
            return "0x1"

        reason = await wcfg.verify_configured_chain(fake_rpc, 11155111, "sepolia")
        assert reason is not None
        assert "chainId" in reason

    async def test_probe_failure_only_warns(self):
        async def fake_rpc(method, params):
            raise RuntimeError("rpc down")

        assert await wcfg.verify_configured_chain(fake_rpc, 11155111, "sepolia") is None
