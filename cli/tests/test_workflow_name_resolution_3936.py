"""#3936 CLI-WORKFLOW-LIST-RUN-ID-1 pins.

``workflow list`` shows the display ``name`` (e.g. ``s66-probe``) while the
coordinator keys workflows by ``id`` (``agent_<hex>``) — ``run``/``stop``
404'd on the name. ``_resolve_workflow_id`` now accepts either: a direct
GET pass-through for ids, and an exact ``name`` match via the list
endpoint on 404.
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


def _invoke(runner, args, get_side_effect=None, post_return=None):
    config_obj = SimpleNamespace(coordinator_api_url="http://coord.test", coordinator_api_key=None)
    httpx_mock = MagicMock()
    if get_side_effect is not None:
        httpx_mock.get.side_effect = get_side_effect
    else:
        httpx_mock.get.return_value = _resp(200, {})
    httpx_mock.post.return_value = post_return or _resp(200, {"execution_id": "ex-1", "status": "Running"})
    with (
        patch("aitbc_cli.commands.workflow.get_config", return_value=config_obj),
        patch("aitbc_cli.commands.workflow.auth_headers", return_value={}),
        patch("httpx.get", httpx_mock.get),
        patch("httpx.post", httpx_mock.post),
    ):
        result = runner.invoke(workflow, args)
    return result, httpx_mock


def _name_lookup(get_return_404=True):
    """GET side_effect: /workflows/{name} 404s, /workflows lists s66-probe."""

    def side_effect(url, **kwargs):
        if url.endswith("/v1/agents/workflows"):
            return _resp(
                200,
                [{"id": "agent_83723e84", "name": "s66-probe", "version": "1.0.0", "steps": {"a": {}}}],
            )
        if url.endswith("/workflows/s66-probe"):
            return _resp(404, {"detail": "Workflow not found"})
        return _resp(200, {"id": "agent_83723e84"})

    return side_effect


def test_run_accepts_display_name(runner):
    """The S66 repro: --workflow-name s66-probe must reach the id-keyed execute route."""
    result, mock = _invoke(runner, ["run", "--workflow-name", "s66-probe"], get_side_effect=_name_lookup())
    assert result.exit_code == 0, result.output
    posted_url = mock.post.call_args[0][0]
    assert posted_url == "http://coord.test/v1/agents/workflows/agent_83723e84/execute"
    payload = mock.post.call_args.kwargs["json"]
    assert payload["workflow_id"] == "agent_83723e84"


def test_run_by_id_skips_list_lookup(runner):
    """An id ref resolves on the direct GET — the list endpoint is never hit."""
    calls = []

    def side_effect(url, **kwargs):
        calls.append(url)
        return _resp(200, {"id": "agent_83723e84"})

    result, mock = _invoke(runner, ["run", "--workflow-name", "agent_83723e84"], get_side_effect=side_effect)
    assert result.exit_code == 0, result.output
    assert all(url.endswith("/workflows/agent_83723e84") for url in calls)
    assert mock.post.call_args[0][0].endswith("/workflows/agent_83723e84/execute")


def test_dry_run_accepts_display_name(runner):
    result, mock = _invoke(runner, ["run", "--workflow-name", "s66-probe", "--dry-run"], get_side_effect=_name_lookup())
    assert result.exit_code == 0, result.output
    assert "agent_83723e84" in result.output
    mock.post.assert_not_called()


def test_stop_accepts_display_name(runner):
    result, mock = _invoke(
        runner,
        ["stop", "--workflow-name", "s66-probe", "--execution-id", "ex-1"],
        get_side_effect=_name_lookup(),
    )
    assert result.exit_code == 0, result.output
    assert mock.post.call_args[0][0] == "http://coord.test/v1/agents/workflows/agent_83723e84/cancel"


def test_ambiguous_name_aborts(runner):
    def side_effect(url, **kwargs):
        if url.endswith("/v1/agents/workflows"):
            return _resp(
                200,
                [
                    {"id": "agent_aaa", "name": "dup", "steps": {}},
                    {"id": "agent_bbb", "name": "dup", "steps": {}},
                ],
            )
        return _resp(404, {"detail": "Workflow not found"})

    result, mock = _invoke(runner, ["run", "--workflow-name", "dup"], get_side_effect=side_effect)
    assert result.exit_code != 0
    assert "ambiguous" in result.output
    mock.post.assert_not_called()


def test_unknown_name_still_refuses(runner):
    def side_effect(url, **kwargs):
        if url.endswith("/v1/agents/workflows"):
            return _resp(200, [])
        return _resp(404, {"detail": "Workflow not found"})

    result, mock = _invoke(runner, ["run", "--workflow-name", "ghost"], get_side_effect=side_effect)
    assert result.exit_code != 0
    assert "Unknown workflow" in result.output
    mock.post.assert_not_called()
