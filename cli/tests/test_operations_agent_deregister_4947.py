"""#4947: ``aitbc operations agent deregister`` must authenticate.

The route is agent-scoped (admin or self), so the command now resolves an
admin credential instead of posting bare: ``--api-key`` first, then
``COORDINATOR_API_KEY`` (process env / config / the hub's
``aitbc-agent-coordinator.env`` via ``coordinator_env``), then the stored
admin login. The shared coordinator key is passed as ``explicit_key`` so a
stored client-role JWT cannot shadow it into a 403.
"""

from unittest.mock import MagicMock, patch

from click.testing import CliRunner, Result

import aitbc_cli.commands.operations as ops_mod
from aitbc_cli.utils import coordinator_env


def _invoke(args: list[str]) -> tuple[Result, MagicMock]:
    client = MagicMock()
    client.post.return_value = {"status": "success"}
    with patch.object(ops_mod, "AITBCHTTPClient", return_value=client):
        result = CliRunner().invoke(ops_mod.operations, args=["agent", "deregister", *args])
    return result, client


def test_deregister_posts_to_agent_route():
    result, client = _invoke(["--agent-id", "agent-1"])
    assert result.exit_code == 0, result.output
    assert client.post.call_args.args[0] == "/v1/agents/agent-1/deregister"


def _config(coordinator_api_key=None):
    return type("Cfg", (), {"agent_coordinator_url": "", "coordinator_api_key": coordinator_api_key})()


def test_deregister_prefers_config_coordinator_key(monkeypatch):
    """config.coordinator_api_key wins over the service env file."""
    monkeypatch.setattr(ops_mod, "get_config", lambda: _config("cfg-key"))
    monkeypatch.setattr(ops_mod, "_coordinator_service_api_key", lambda: "file-key")
    seen = {}

    def _record(explicit_key, config_key, **kwargs):
        seen["explicit_key"] = explicit_key
        seen["credential"] = kwargs.get("credential")
        return {}

    with patch.object(ops_mod, "auth_client_kwargs", side_effect=_record):
        result, _client = _invoke(["--agent-id", "agent-1"])
    assert result.exit_code == 0, result.output
    assert seen["explicit_key"] == "cfg-key"
    assert seen["credential"] == "admin"


def test_deregister_falls_back_to_service_env_key(monkeypatch):
    """No configured key → the hub's aitbc-agent-coordinator.env supplies it."""
    monkeypatch.setattr(ops_mod, "get_config", lambda: _config(None))
    monkeypatch.setattr(ops_mod, "_coordinator_service_api_key", lambda: "file-key")
    seen = {}

    def _record(explicit_key, config_key, **kwargs):
        seen["explicit_key"] = explicit_key
        return {}

    with patch.object(ops_mod, "auth_client_kwargs", side_effect=_record):
        result, _client = _invoke(["--agent-id", "agent-1"])
    assert result.exit_code == 0, result.output
    assert seen["explicit_key"] == "file-key"


def test_deregister_without_any_key_still_invokes(monkeypatch):
    """No credential anywhere → empty kwargs; the server answers 401/403."""
    monkeypatch.setattr(ops_mod, "get_config", lambda: _config(None))
    monkeypatch.setattr(ops_mod, "_coordinator_service_api_key", lambda: None)
    with patch.object(ops_mod, "auth_client_kwargs", return_value={}) as m:
        result, client = _invoke(["--agent-id", "agent-1"])
    assert result.exit_code == 0, result.output
    assert m.call_args.args[0] is None
    assert m.call_args.kwargs["credential"] == "admin"


def test_coordinator_api_key_reads_service_env(tmp_path, monkeypatch):
    env = tmp_path / "aitbc-agent-coordinator.env"
    env.write_text('# comment\nCOORDINATOR_API_KEY="svc-key"\nOTHER=1\n')
    monkeypatch.delenv("COORDINATOR_API_KEY", raising=False)
    assert coordinator_env.coordinator_api_key(str(env)) == "svc-key"


def test_coordinator_api_key_env_var_wins(tmp_path, monkeypatch):
    env = tmp_path / "aitbc-agent-coordinator.env"
    env.write_text("COORDINATOR_API_KEY=file-key\n")
    monkeypatch.setenv("COORDINATOR_API_KEY", "env-key")
    assert coordinator_env.coordinator_api_key(str(env)) == "env-key"


def test_coordinator_api_key_missing_file(tmp_path, monkeypatch):
    monkeypatch.delenv("COORDINATOR_API_KEY", raising=False)
    assert coordinator_env.coordinator_api_key(str(tmp_path / "absent.env")) is None
