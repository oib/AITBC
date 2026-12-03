"""#3971: ``aitbc http call`` must resolve hub-only service bases from config.

``coordinator-api`` and ``agent-coordinator`` do not run on customer nodes,
so the hardcoded ``127.0.0.1`` defaults in ``_SERVICE_BASES`` are dead ports
there. The effective config already resolves the hub mounts
(``coordinator_api_url`` -> ``https://<hub>/c/v1``,
``agent_coordinator_url`` -> ``https://<hub>/agent``); ``http call`` now
prefers them and keeps localhost only as the shop/hub fallback.
"""

from __future__ import annotations

import json
from typing import Any

import pytest
from click.testing import CliRunner

from aitbc_cli.commands import http as http_module
from aitbc_cli.commands.http import _service_base, call_http


class _Config:
    def __init__(self, **kwargs: Any):
        self.coordinator_api_url = kwargs.get("coordinator_api_url", "")
        self.agent_coordinator_url = kwargs.get("agent_coordinator_url", "")


@pytest.fixture
def runner():
    return CliRunner()


def test_coordinator_api_strips_v1_mount(monkeypatch):
    monkeypatch.setattr(
        http_module,
        "get_config",
        lambda: _Config(coordinator_api_url="https://hub.example.net/c/v1"),
    )
    assert _service_base("coordinator-api") == "https://hub.example.net/c"


def test_coordinator_api_keeps_non_v1_base(monkeypatch):
    monkeypatch.setattr(
        http_module,
        "get_config",
        lambda: _Config(coordinator_api_url="http://127.0.0.1:8203"),
    )
    assert _service_base("coordinator-api") == "http://127.0.0.1:8203"


def test_agent_coordinator_keeps_agent_mount(monkeypatch):
    monkeypatch.setattr(
        http_module,
        "get_config",
        lambda: _Config(agent_coordinator_url="https://hub.example.net/agent"),
    )
    assert _service_base("agent-coordinator") == "https://hub.example.net/agent"


def test_empty_config_falls_back_to_localhost(monkeypatch):
    monkeypatch.setattr(http_module, "get_config", lambda: _Config())
    assert _service_base("coordinator-api") == "http://127.0.0.1:8203"
    assert _service_base("agent-coordinator") == "http://127.0.0.1:8107"


def test_config_failure_falls_back_to_localhost(monkeypatch):
    def _boom():
        raise RuntimeError("no config")

    monkeypatch.setattr(http_module, "get_config", _boom)
    assert _service_base("coordinator-api") == "http://127.0.0.1:8203"
    assert _service_base("agent-coordinator") == "http://127.0.0.1:8107"


def test_other_services_ignore_config(monkeypatch):
    monkeypatch.setattr(
        http_module,
        "get_config",
        lambda: _Config(
            coordinator_api_url="https://hub.example.net/c/v1",
            agent_coordinator_url="https://hub.example.net/agent",
        ),
    )
    assert _service_base("market") == "http://127.0.0.1:8102"
    assert _service_base("unknown-svc") is None


def test_url_flag_wins_over_config(runner, monkeypatch):
    seen: dict[str, Any] = {}

    class _Client:
        def __init__(self, **kwargs):
            seen["base_url"] = kwargs.get("base_url")

        def get_json(self, path, params=None):
            return {"ok": True, "path": path}

        def close(self):
            pass

    monkeypatch.setattr(http_module, "AITBCHTTPClient", _Client)
    monkeypatch.setattr(
        http_module,
        "get_config",
        lambda: _Config(coordinator_api_url="https://hub.example.net/c/v1"),
    )
    result = runner.invoke(
        call_http,
        ["coordinator-api", "v1/jobs", "--url", "http://127.0.0.1:9999"],
        obj={"output_format": "json"},
    )
    assert result.exit_code == 0, result.output
    assert seen["base_url"] == "http://127.0.0.1:9999"


def test_coordinator_api_request_uses_mount_root(runner, monkeypatch):
    seen: dict[str, Any] = {}

    class _Client:
        def __init__(self, **kwargs):
            seen["base_url"] = kwargs.get("base_url")

        def get_json(self, path, params=None):
            seen["path"] = path
            return {"ok": True}

        def close(self):
            pass

    monkeypatch.setattr(http_module, "AITBCHTTPClient", _Client)
    monkeypatch.setattr(
        http_module,
        "get_config",
        lambda: _Config(coordinator_api_url="https://hub.example.net/c/v1"),
    )
    result = runner.invoke(
        call_http,
        ["coordinator-api", "v1/jobs"],
        obj={"output_format": "json"},
    )
    assert result.exit_code == 0, result.output
    # /c/v1 mount + caller's v1/... path must not double the prefix.
    assert seen["base_url"] == "https://hub.example.net/c"
    assert seen["path"] == "v1/jobs"
    assert json.loads(result.output)["ok"] is True
