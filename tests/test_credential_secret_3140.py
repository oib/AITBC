"""AUDIT-KEYCUSTODY-1 (#3140) — crown-jewel secrets resolve from systemd credentials.

Plaintext env vars hand an ``aitbc``-user compromise permanent offline
signing power. ``aitbc.utils.credentials`` generalizes the ops-signer
pattern: ``$CREDENTIALS_DIRECTORY/<cred>`` first, sealed-file
``systemd-creds decrypt`` fallback (LXC), env var last. These pins die on
the unfixed tree where no credential resolution exists.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from aitbc.utils.credentials import credential_name_for, credential_secret, resolve_secret


def _cred_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str, value: str) -> None:
    monkeypatch.setenv("CREDENTIALS_DIRECTORY", str(tmp_path))
    (tmp_path / name).write_text(value + "\n")


def test_credential_name_for_maps_env_names() -> None:
    assert credential_name_for("PROPOSER_KEY") == "proposer-key"
    assert credential_name_for("VALIDATOR_KEYS") == "validator-keys"
    assert credential_name_for("GENESIS_WALLET_PRIVATE_KEY") == "genesis-wallet-private-key"
    assert credential_name_for("BOND_SLASH_PRIVATE_KEY") == "bond-slash-private-key"


def test_credentials_dir_wins_over_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _cred_dir(tmp_path, monkeypatch, "proposer-key", "cred-secret")
    monkeypatch.setenv("PROPOSER_KEY", "env-secret")
    assert credential_secret("PROPOSER_KEY") == "cred-secret"
    assert resolve_secret("PROPOSER_KEY") == "cred-secret"


def test_env_fallback_when_no_credential(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("CREDENTIALS_DIRECTORY", raising=False)
    monkeypatch.delenv("PROPOSER_KEY_CREDENTIAL_FILE", raising=False)
    monkeypatch.setenv("PROPOSER_KEY", "env-secret")
    assert credential_secret("PROPOSER_KEY") is None
    assert resolve_secret("PROPOSER_KEY") == "env-secret"


def test_unset_returns_empty_string(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("CREDENTIALS_DIRECTORY", raising=False)
    monkeypatch.delenv("PROPOSER_KEY", raising=False)
    assert resolve_secret("PROPOSER_KEY") == ""


def test_empty_credential_falls_through(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _cred_dir(tmp_path, monkeypatch, "proposer-key", "")
    monkeypatch.setenv("PROPOSER_KEY", "env-secret")
    assert resolve_secret("PROPOSER_KEY") == "env-secret"


def _fake_decrypt(monkeypatch: pytest.MonkeyPatch, value: str, rc: int = 0):
    calls: list[list[str]] = []

    def fake_run(argv, **kwargs):
        calls.append(list(argv))
        return subprocess.CompletedProcess(argv, rc, stdout=value.encode() if rc == 0 else b"", stderr=b"")

    monkeypatch.setattr(subprocess, "run", fake_run)
    return calls


def test_sealed_file_decrypt_via_credential_file_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("CREDENTIALS_DIRECTORY", raising=False)
    sealed = tmp_path / "proposer-key.sealed"
    sealed.write_text("sealed")
    monkeypatch.setenv("PROPOSER_KEY_CREDENTIAL_FILE", str(sealed))
    monkeypatch.setenv("PROPOSER_KEY", "env-secret")
    calls = _fake_decrypt(monkeypatch, "decrypted-secret\n")
    assert resolve_secret("PROPOSER_KEY") == "decrypted-secret"
    assert calls and "systemd-creds" in calls[0][0] and "decrypt" in calls[0]
    assert "--name=proposer-key" in calls[0]


def test_sealed_default_path_under_config_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import aitbc.constants

    monkeypatch.delenv("CREDENTIALS_DIRECTORY", raising=False)
    monkeypatch.delenv("PROPOSER_KEY_CREDENTIAL_FILE", raising=False)
    cred_dir = tmp_path / "credentials"
    cred_dir.mkdir()
    (cred_dir / "validator-keys").write_text("sealed")
    monkeypatch.setattr(aitbc.constants, "CONFIG_DIR", tmp_path)
    _fake_decrypt(monkeypatch, "vk-secret")
    assert resolve_secret("VALIDATOR_KEYS") == "vk-secret"


def test_untraversable_credentials_dir_falls_back_to_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """#3801: EACCES probing the sealed file must not escape — env fallback."""
    import aitbc.constants

    monkeypatch.delenv("CREDENTIALS_DIRECTORY", raising=False)
    monkeypatch.delenv("PROPOSER_KEY_CREDENTIAL_FILE", raising=False)
    cred_dir = tmp_path / "credentials"
    cred_dir.mkdir()
    (cred_dir / "proposer-key").write_text("sealed")
    monkeypatch.setattr(aitbc.constants, "CONFIG_DIR", tmp_path)
    monkeypatch.setenv("PROPOSER_KEY", "env-secret")
    cred_dir.chmod(0o000)
    try:
        assert credential_secret("PROPOSER_KEY") is None
        assert resolve_secret("PROPOSER_KEY") == "env-secret"
    finally:
        cred_dir.chmod(0o700)


def test_decrypt_failure_falls_back_to_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("CREDENTIALS_DIRECTORY", raising=False)
    sealed = tmp_path / "proposer-key.sealed"
    sealed.write_text("sealed")
    monkeypatch.setenv("PROPOSER_KEY_CREDENTIAL_FILE", str(sealed))
    monkeypatch.setenv("PROPOSER_KEY", "env-secret")
    _fake_decrypt(monkeypatch, "", rc=1)
    assert resolve_secret("PROPOSER_KEY") == "env-secret"


def test_credential_beats_env_for_chain_settings(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """ChainSettings injects mounted credentials over env/env_file values."""
    _cred_dir(tmp_path, monkeypatch, "proposer-key", "cred-proposer-key")
    monkeypatch.setenv("PROPOSER_KEY", "env-proposer-key")
    from aitbc_chain.config import ChainSettings

    settings = ChainSettings()
    assert settings.proposer_key == "cred-proposer-key"


def test_env_value_stands_without_credential(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("CREDENTIALS_DIRECTORY", raising=False)
    monkeypatch.delenv("PROPOSER_KEY_CREDENTIAL_FILE", raising=False)
    monkeypatch.setenv("PROPOSER_KEY", "env-proposer-key")
    from aitbc_chain.config import ChainSettings

    settings = ChainSettings()
    assert settings.proposer_key == "env-proposer-key"


def test_bridge_credit_keys_json_credential_wins(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """bridge_credit_private_key resolves BRIDGE_RELEASE_KEYS_JSON via credentials."""
    _cred_dir(tmp_path, monkeypatch, "bridge-release-keys-json", '{"bc-2": "cred-key"}')
    monkeypatch.delenv("BRIDGE_RELEASE_KEYS_JSON", raising=False)
    from aitbc_chain.state.bridge_credit import bridge_credit_private_key

    assert bridge_credit_private_key("bc-2") == "cred-key"


def test_bridge_credit_keys_json_env_fallback(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("CREDENTIALS_DIRECTORY", raising=False)
    monkeypatch.delenv("BRIDGE_RELEASE_KEYS_JSON_CREDENTIAL_FILE", raising=False)
    monkeypatch.setenv("BRIDGE_RELEASE_KEYS_JSON", '{"bc-2": "env-key"}')
    from aitbc_chain.state.bridge_credit import bridge_credit_private_key

    assert bridge_credit_private_key("bc-2") == "env-key"
