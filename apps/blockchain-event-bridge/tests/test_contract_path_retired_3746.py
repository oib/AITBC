"""#3746 — the contract-event path is retired, not stubbed.

The agent-daemon and five contract-event handlers only logged "Would call…"
and every stub run still counted as a successfully processed event. With the
action-handler layer gone (#3745) the remaining contract subscriber fed only
metric-only stubs, so the whole path — subscriber, dispatch methods, config
knobs, env surface — is deleted rather than kept as scaffolding.
"""

import importlib
from pathlib import Path

import pytest
from blockchain_event_bridge.bridge import BlockchainEventBridge
from blockchain_event_bridge.config import Settings

APP_ROOT = Path(__file__).resolve().parents[1]
SRC = APP_ROOT / "src" / "blockchain_event_bridge"


@pytest.mark.parametrize(
    "attr",
    [
        "subscribe_contracts",
        "agent_staking_address",
        "performance_verifier_address",
        "market_address",
        "bounty_address",
        "bridge_address",
        "polling_interval_seconds",
    ],
)
def test_contract_settings_removed(attr):
    assert attr not in Settings.model_fields
    assert not hasattr(Settings(), attr)


@pytest.mark.parametrize(
    "method",
    [
        "handle_staking_event",
        "handle_performance_event",
        "handle_market_event",
        "handle_bounty_event",
        "handle_bridge_event",
    ],
)
def test_contract_event_stubs_removed(method):
    assert not hasattr(BlockchainEventBridge, method)


def test_contract_subscriber_module_removed():
    with pytest.raises(ModuleNotFoundError):
        importlib.import_module("blockchain_event_bridge.event_subscribers.contracts")
    assert not (SRC / "event_subscribers" / "contracts.py").exists()


def test_bridge_has_no_contract_subscriber_slot():
    bridge = BlockchainEventBridge(Settings())
    assert not hasattr(bridge, "contract_subscriber")


def test_env_example_has_no_contract_surface():
    env_example = (APP_ROOT / ".env.example").read_text()
    for dead in (
        "SUBSCRIBE_CONTRACTS",
        "AGENT_STAKING_ADDRESS",
        "PERFORMANCE_VERIFIER_ADDRESS",
        "MARKET_ADDRESS",
        "BOUNTY_ADDRESS",
        "BRIDGE_ADDRESS",
        "POLLING_INTERVAL_SECONDS",
    ):
        assert dead not in env_example


def test_config_comments_do_not_claim_handlers():
    config_src = (SRC / "config.py").read_text()
    assert "action handlers" not in config_src
    assert "coordinator/agent" not in config_src
