"""#2107: operations agent/ai commands must resolve the agent coordinator
URL from config instead of hardcoding http://localhost:8107."""

from unittest.mock import MagicMock, patch

from click.testing import CliRunner, Result

import aitbc_cli.commands.operations as ops_mod


def _invoke_register(args: list[str]) -> tuple[Result, MagicMock]:
    client = MagicMock()
    client.post.return_value = {"status": "success"}
    with patch.object(ops_mod, "AITBCHTTPClient", return_value=client):
        result = CliRunner().invoke(ops_mod.operations, args=["agent", "register", *args])
    return result, client


def test_agent_coordinator_url_uses_config(monkeypatch):
    monkeypatch.setattr(
        ops_mod,
        "get_config",
        lambda: type("Cfg", (), {"agent_coordinator_url": "http://agent-coord:8107"})(),
    )
    assert ops_mod._agent_coordinator_url() == "http://agent-coord:8107"


def test_agent_coordinator_url_default(monkeypatch):
    monkeypatch.setattr(ops_mod, "get_config", lambda: type("Cfg", (), {"agent_coordinator_url": ""})())
    assert ops_mod._agent_coordinator_url() == "http://localhost:8107"


def test_register_sends_agent_type_default_worker():
    """#4739: the registry schema requires agent_type; the deprecated
    operations register must send it (default worker) or every call 422s."""
    result, client = _invoke_register(["--agent-id", "agent-1"])
    assert result.exit_code == 0, result.output
    sent = client.post.call_args.kwargs["json"]
    assert sent["agent_type"] == "worker"
    assert sent["agent_id"] == "agent-1"


def test_register_agent_type_option():
    result, client = _invoke_register(["--agent-id", "agent-2", "--agent-type", "specialist"])
    assert result.exit_code == 0, result.output
    assert client.post.call_args.kwargs["json"]["agent_type"] == "specialist"
