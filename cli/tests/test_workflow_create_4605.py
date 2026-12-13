"""#4605 WORKFLOW-CREATE-CLI-GAP-1 pins.

``aitbc workflow`` had list/run/status/stop but no create — the only way to
register a coordinator workflow was a raw admin POST, which scenario play
forbids. ``workflow create`` now POSTs AgentWorkflowCreate to
``/v1/agents/workflows`` with the same admin credential resolution as the
rest of the group.
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from click.testing import CliRunner

from aitbc_cli.commands.workflow import workflow


@pytest.fixture
def runner():
    return CliRunner()


def _resp(status, body):
    r = MagicMock()
    r.status_code = status
    r.json.return_value = body
    r.text = json.dumps(body)
    return r


def _steps_file(tmp_path, payload=None):
    p = tmp_path / "steps.json"
    p.write_text(json.dumps(payload if payload is not None else {"step_1": {"action": "noop"}}))
    return str(p)


def _invoke(runner, args, post_return=None):
    config_obj = SimpleNamespace(coordinator_api_url="http://coord.test", coordinator_api_key=None)
    post = MagicMock(return_value=post_return or _resp(200, {"id": "agent_abc123", "name": "gpu-market"}))
    with (
        patch("aitbc_cli.commands.workflow.get_config", return_value=config_obj),
        patch("aitbc_cli.commands.workflow.auth_headers", return_value={}),
        patch("httpx.post", post),
    ):
        result = runner.invoke(workflow, args)
    return result, post


def test_create_posts_agentworkflowcreate(runner, tmp_path):
    steps = _steps_file(tmp_path)
    result, post = _invoke(runner, ["create", "--name", "gpu-market", "--steps-file", steps])
    assert result.exit_code == 0, result.output
    assert post.call_count == 1
    url = post.call_args.args[0]
    assert url == "http://coord.test/v1/agents/workflows"
    payload = post.call_args.kwargs["json"]
    assert payload["name"] == "gpu-market"
    assert payload["steps"] == {"step_1": {"action": "noop"}}
    assert payload["tags"] == []
    assert payload["is_public"] is False
    assert payload["requires_verification"] is True
    assert payload["verification_level"] == "basic"
    # money field serialized as string — never a float
    assert payload["max_cost_budget"] == "0.0"
    assert "agent_abc123" in result.output
    assert "workflow run --workflow-name agent_abc123" in result.output


def test_create_options_map_to_payload(runner, tmp_path):
    steps = _steps_file(tmp_path)
    deps = tmp_path / "deps.json"
    deps.write_text(json.dumps({"step_2": ["step_1"]}))
    result, post = _invoke(
        runner,
        [
            "create",
            "--name",
            "nightly",
            "--description",
            "digest",
            "--steps-file",
            steps,
            "--dependencies-file",
            str(deps),
            "--tags",
            "report",
            "--tags",
            "nightly",
            "--is-public",
            "--max-execution-time",
            "600",
            "--max-cost-budget",
            "1.25",
            "--no-verification",
            "--verification-level",
            "full",
        ],
    )
    assert result.exit_code == 0, result.output
    payload = post.call_args.kwargs["json"]
    assert payload["description"] == "digest"
    assert payload["dependencies"] == {"step_2": ["step_1"]}
    assert payload["tags"] == ["report", "nightly"]
    assert payload["is_public"] is True
    assert payload["max_execution_time"] == 600
    assert payload["max_cost_budget"] == "1.25"
    assert payload["requires_verification"] is False
    assert payload["verification_level"] == "full"


def test_create_403_surfaces_admin_hint(runner, tmp_path):
    steps = _steps_file(tmp_path)
    result, _ = _invoke(
        runner, ["create", "--name", "x", "--steps-file", steps], post_return=_resp(403, {"detail": "Role required"})
    )
    assert result.exit_code != 0
    assert "admin" in result.output.lower()


def test_create_rejects_non_dict_steps(runner, tmp_path):
    steps = _steps_file(tmp_path, payload=["not", "a", "dict"])
    result, post = _invoke(runner, ["create", "--name", "x", "--steps-file", steps])
    assert result.exit_code != 0
    assert "JSON object" in result.output
    assert post.call_count == 0


def test_create_rejects_invalid_json(runner, tmp_path):
    bad = tmp_path / "bad.json"
    bad.write_text("{not json")
    result, post = _invoke(runner, ["create", "--name", "x", "--steps-file", str(bad)])
    assert result.exit_code != 0
    assert "Invalid JSON" in result.output
    assert post.call_count == 0
