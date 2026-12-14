"""JOBID-PREFIX-UX-1 (#4696): job/task ids from different subsystems must be
distinguishable in CLI output.

``sw_job_…`` ids are market-minted (escrow-backed), ``atask_…`` ids are
agent-coordinator tasks, and coordinator jobs arrive as bare uuid hex or
``job-…``/``job_…``/``manual_…``. ``job_kind`` classifies by prefix and the
list/status renderers surface it as a ``kind``/``job_kind``/``task_kind``
field.
"""

from __future__ import annotations

import json
from typing import Any, cast
from unittest.mock import MagicMock, patch

import pytest
from click.testing import CliRunner

from aitbc_cli.commands.ai import ai
from aitbc_cli.commands.market import market
from aitbc_cli.commands.market import host as host_mod
from aitbc_cli.utils.job_id import job_kind


@pytest.mark.parametrize(
    ("job_id", "expected"),
    [
        ("sw_job_20261210112304_ca6d9915b52e0327", "market"),
        ("atask_20261210112304_ab12cd34", "agent-task"),
        ("job-123", "coordinator"),
        ("job_123", "coordinator"),
        ("manual_ab12cd34", "coordinator"),
        ("a1b2c3d4e5f6a1b2c3d4e5f6a1b2c3d4", "coordinator"),
        ("01234567-89ab-cdef-0123-456789abcdef", "unknown"),
        ("something-else", "unknown"),
        ("", "unknown"),
        (None, "unknown"),
    ],
)
def test_job_kind_classifies_prefixes(job_id, expected):
    assert job_kind(job_id) == expected


# --- aitbc ai jobs -------------------------------------------------------

_LIST_RESULT: dict[str, Any] = {
    "items": [
        {"job_id": "a1b2c3d4e5f6a1b2c3d4e5f6a1b2c3d4", "state": "QUEUED"},
        {"job_id": "sw_job_20261210112304_ca6d9915b52e0327", "state": "RUNNING"},
    ],
    "total": 2,
    "has_more": False,
    "limit": 10,
    "offset": 0,
}


def _ai_client(result):
    client = MagicMock()
    client.get.return_value = result
    config = MagicMock()
    config.coordinator_api_url = "http://localhost:8203"
    config.api_key = "test-key"
    return client, config


def test_ai_jobs_table_shows_kind_column():
    runner = CliRunner()
    client, config = _ai_client(_LIST_RESULT)
    with (
        patch("aitbc_cli.commands.ai.AITBCHTTPClient", return_value=client),
        patch("aitbc_cli.commands.ai.get_config", return_value=config),
    ):
        result = runner.invoke(ai, ["jobs", "--format", "table"], obj={"output_format": "table"})
    assert result.exit_code == 0, result.output
    assert "kind" in result.output
    assert "coordinator" in result.output and "market" in result.output


def test_ai_status_adds_job_kind():
    runner = CliRunner()
    client, config = _ai_client({"job_id": "atask_x", "state": "RUNNING"})
    with (
        patch("aitbc_cli.commands.ai.AITBCHTTPClient", return_value=client),
        patch("aitbc_cli.commands.ai.get_config", return_value=config),
    ):
        result = runner.invoke(
            ai, ["status", "--job-id", "atask_x", "--format", "json"], obj={"output_format": "json", "api_key": "test-key"}
        )
    assert result.exit_code == 0, result.output
    assert cast(Any, json.loads(result.output))["job_kind"] == "agent-task"


# --- aitbc market jobs ----------------------------------------------------


class _ArrayClient:
    def get_json(self, path, params=None):
        return [
            {"job_id": "sw_job_20261210112304_ca6d9915b52e0327", "state": "active"},
            {"job_id": "job-1", "state": "completed"},
        ]

    def close(self):
        pass


def test_market_jobs_rows_carry_job_kind():
    runner = CliRunner()
    with patch.object(host_mod, "_hub_market_client", lambda *a, **kw: _ArrayClient()):
        result = runner.invoke(market, ["jobs", "--output", "json"], obj={"output_format": "json"})
    assert result.exit_code == 0, result.output
    rows = cast(Any, json.loads(result.output))
    assert [row["job_kind"] for row in rows] == ["market", "coordinator"]
