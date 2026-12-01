"""#3701: bridge-monitor unit loads only its own env file.

The unit used to pull ``blockchain.env`` + ``node.env`` +
``blockchain-secrets.env`` into a process that parses untrusted bridge
deposit transactions and external oracle JSON — cluster credentials it
never uses (RPC settlement key, JWT secret, wallet API key, coordinator
and follower keys) shared a process with the payout signing key.

The unit now loads only ``aitbc-bridge-monitor.env`` and sets
``UMask=0077``; ``setup.sh`` consolidates the non-secret variables the
app still reads (``BLOCKCHAIN_RPC_URL``, ``CHAIN_ID``,
``GENESIS_WALLET_ADDRESS``) into that file. The legacy
``GENESIS_WALLET_PRIVATE_KEY`` payout fallback is deliberately not
consolidated — ``BRIDGE_PAYOUT_PRIVATE_KEY`` is the supported credential.
"""

from __future__ import annotations

import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]
UNIT = REPO_ROOT / "apps/bridge-monitor/aitbc-bridge-monitor.service"
SETUP = REPO_ROOT / "scripts/deployment/setup.sh"


def _unit_text() -> str:
    return UNIT.read_text()


def test_unit_loads_only_the_monitor_env_file() -> None:
    env_files = re.findall(r"^EnvironmentFile=(\S+)", _unit_text(), re.M)
    assert env_files == ["/etc/aitbc/aitbc-bridge-monitor.env"]


def test_unit_drops_every_shared_env_file() -> None:
    text = _unit_text()
    for shared in ("blockchain.env", "node.env", "blockchain-secrets.env"):
        assert f"EnvironmentFile=/etc/aitbc/{shared}" not in text
        # the optional-prefix form must not sneak back either
        assert f"EnvironmentFile=-/etc/aitbc/{shared}" not in text


def test_unit_sets_owner_only_umask() -> None:
    assert re.search(r"^UMask=0077$", _unit_text(), re.M)


def test_setup_consolidates_app_read_keys() -> None:
    """Fresh installs must not lose the non-secret vars the app reads:
    the consolidation block copies them from the shared files into the
    monitor env — but only when the env file already exists (the payout
    key is operator-provisioned, never generated)."""
    text = SETUP.read_text()
    block_start = text.index("#3701")
    block_end = text.index('umask "$_creds_umask"', block_start)
    block = text[block_start:block_end]
    for key in ("BLOCKCHAIN_RPC_URL", "CHAIN_ID", "GENESIS_WALLET_ADDRESS"):
        assert key in block
    # the payout-key fallback stays out — least privilege (the comment
    # may name it, but it must never be a consolidated key)
    keys_array = block.split("_bridge_mon_keys=(", 1)[1].split(")", 1)[0]
    assert "GENESIS_WALLET_PRIVATE_KEY" not in keys_array
    # probe order mirrors the old unit precedence (node.env won over
    # blockchain-secrets.env, which won over blockchain.env)
    node_at = block.index("node.env")
    secrets_at = block.index("blockchain-secrets.env", node_at)
    base_at = block.index("blockchain.env", secrets_at)
    assert node_at < secrets_at < base_at
