"""``aitbc config export`` must redact every secret-class key, not just
``api_key`` — ``wallet_api_key`` printed in clear was the #4729 leak.
``config import`` must skip the ``***REDACTED***`` placeholders an export
writes instead of storing them as literal credentials.
"""

import json

import pytest
import yaml
from click.testing import CliRunner

from aitbc_cli.commands.config import config


@pytest.fixture
def runner():
    return CliRunner()


@pytest.fixture
def cfg(tmp_path, monkeypatch):
    """A temp local config file wired in via AITBC_CONFIG_FILE."""
    f = tmp_path / "aitbc.yaml"
    f.write_text(
        "coordinator_api_url: http://hub.example:8201\n"
        "blockchain_rpc_url: http://127.0.0.1:8202\n"
        "api_key: sk-api-secret\n"
        f"wallet_api_key: {'deadbeef' * 6}\n"
        f"genesis_wallet_private_key: {'ab' * 32}\n"
        "timeout: 60\n"
    )
    monkeypatch.setenv("AITBC_CONFIG_FILE", str(f))
    return f


def test_export_redacts_all_secret_keys(runner, cfg):
    result = runner.invoke(config, obj={"output_format": "table"}, args=["export"])
    assert result.exit_code == 0, result.output
    out = yaml.safe_load(result.output)
    for key in ("api_key", "wallet_api_key", "genesis_wallet_private_key"):
        assert out[key] == "***REDACTED***", key
    # non-secret values survive
    assert out["coordinator_api_url"] == "http://hub.example:8201"
    assert out["timeout"] == 60
    assert "sk-api-secret" not in result.output
    assert "deadbeef" not in result.output


def test_export_json_redacts_secret_keys(runner, cfg):
    result = runner.invoke(config, obj={"output_format": "json"}, args=["export", "--format", "json"])
    assert result.exit_code == 0, result.output
    out = json.loads(result.output)
    assert out["wallet_api_key"] == "***REDACTED***"
    assert out["api_key"] == "***REDACTED***"


def test_export_keeps_url_values_visible(runner, cfg):
    """Connection-string names are documented lookups — not redacted."""
    result = runner.invoke(config, obj={"output_format": "table"}, args=["export"])
    out = yaml.safe_load(result.output)
    assert out["blockchain_rpc_url"] == "http://127.0.0.1:8202"


def test_import_skips_redacted_placeholders(runner, cfg, tmp_path):
    exported = runner.invoke(config, obj={"output_format": "table"}, args=["export"])
    assert exported.exit_code == 0, exported.output
    imp = tmp_path / "roundtrip.yaml"
    imp.write_text(exported.output)

    result = runner.invoke(
        config,
        obj={"output_format": "table"},
        args=["import-config", "--file-path", str(imp), "--merge"],
    )
    assert result.exit_code == 0, result.output
    written = yaml.safe_load(cfg.read_text())
    # placeholders were skipped — the real secrets survived the round trip
    assert written["api_key"] == "sk-api-secret"
    assert written["wallet_api_key"] == "deadbeef" * 6
    assert "Skipped redacted placeholder" in result.output
