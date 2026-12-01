"""#3464: agent-coordinator unit loads only its own env file.

The unit used to pull ``blockchain.env`` + ``node.env`` +
``blockchain-secrets.env`` into the internet-facing coordinator process,
so cluster credentials it never uses shared a process with the faucet and
treasury signing keys. The unit now loads only
``aitbc-agent-coordinator.env``, sets ``UMask=0077`` (DB files were 0644),
and ``setup.sh`` consolidates the app-read variables into that file.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
UNIT = REPO_ROOT / "apps/agent-coordinator/aitbc-agent-coordinator.service"
SETUP = REPO_ROOT / "scripts/deployment/setup.sh"


def _unit_text() -> str:
    return UNIT.read_text()


def test_unit_loads_only_the_coordinator_env_file() -> None:
    env_files = re.findall(r"^EnvironmentFile=(\S+)", _unit_text(), re.M)
    assert env_files == ["/etc/aitbc/aitbc-agent-coordinator.env"]


def test_unit_drops_every_shared_env_file() -> None:
    text = _unit_text()
    for shared in ("blockchain.env", "node.env", "blockchain-secrets.env"):
        assert f"EnvironmentFile=/etc/aitbc/{shared}" not in text


def test_unit_sets_owner_only_umask() -> None:
    assert re.search(r"^UMask=0077$", _unit_text(), re.M)


def test_setup_consolidates_app_read_keys() -> None:
    """Fresh installs must not lose the vars the app reads: the consolidation
    block copies them from the shared files into the coordinator env."""
    text = SETUP.read_text()
    for key in (
        "REDIS_URL",
        "BLOCKCHAIN_RPC_URL",
        "BLOCKCHAIN_RPC_API_KEY",
        "BLOCKCHAIN_RPC_SETTLEMENT_API_KEY",
        "COORDINATOR_API_KEY",
        "FOLLOWER_API_KEY",
        "CHAIN_ID",
    ):
        assert key in text
    # probe order must mirror the old unit precedence: secrets > node > base
    secrets_at = text.index("blockchain-secrets.env")
    node_at = text.index("node.env", secrets_at)
    base_at = text.index("blockchain.env", node_at)
    assert secrets_at < node_at < base_at


class TestSecretKeyNoLongerRequired:
    """SECRET_KEY is only a legacy shared-key credential (#1855); the unit
    no longer supplies it, so config must not demand it."""

    def test_settings_constructs_with_empty_secret_key(self) -> None:
        """``secret_key`` defaults bind at class-definition time, so drive the
        validator directly plus an explicit empty construction."""
        from agent_app.config import Settings

        assert Settings(secret_key="").secret_key == ""

    def test_empty_secret_key_passes_field_validator(self) -> None:
        from agent_app.config import Settings

        assert Settings._validate_secret_key("") == ""

    def test_production_validation_does_not_demand_secret_key(self) -> None:
        from agent_app.config import ConfigLoader, Environment, settings

        original = settings.secret_key
        original_env = settings.environment
        try:
            settings.secret_key = ""
            settings.environment = Environment.PRODUCTION
            errors: list[str] = []
            ConfigLoader._validate_required(errors)
            assert not any("SECRET_KEY" in e for e in errors)
        finally:
            settings.secret_key = original
            settings.environment = original_env

    def test_default_placeholder_still_rejected(self) -> None:
        from agent_app.config import Settings

        with pytest.raises(ValueError, match="default value"):
            Settings._validate_secret_key("default_secret_key_change_in_production")
