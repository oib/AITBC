"""#4874: ``agent-comm status`` on the public (unsigned) record view.

``GET /v1/agents/{id}`` returns the full record only to the agent itself
or an admin (#3424); everyone else — including unsigned callers — gets the
#3131 directory projection: allowlisted metadata under ``profile`` and no
``endpoints``/queue fields at all. The status command used to render absent
fields as real values (``Reputation 0.000`` via ``float(..., 0)``), so an
unsigned read looked like a registered agent with zero reputation. Absent
must render ``N/A``, ``profile`` is the metadata source for that view, and
the output names the view.
"""

from __future__ import annotations

import json
from unittest.mock import MagicMock, patch

import pytest
from click.testing import CliRunner


@pytest.fixture
def runner():
    return CliRunner()


def _obj(fmt="table"):
    return {
        "config": MagicMock(coordinator_api_url="http://coord.local", agent_coordinator_url=None, api_key=None),
        "output_format": fmt,
    }


# Shape of ``_public_agent`` in apps/agent-coordinator routers/agents.py:
# ``identity_verified`` marks the projection; metadata arrives as ``profile``.
_PUBLIC_AGENT = {
    "agent_id": "agent_infer_01",
    "agent_type": "worker",
    "status": "active",
    "capabilities": ["inference", "gpu_compute", "model_serving"],
    "services": [],
    "island_id": "island-1",
    "chain_id": "bc-2",
    "identity_address": "0xabc",
    "identity_verified": False,
    "version": "1.0.0",
    "last_heartbeat": "2026-12-19T10:00:00+00:00",
    "registered_at": "2026-12-19T09:59:00+00:00",
    "profile": {"name": "Inference Agent", "reputation": 0.7, "version": "1.2.0"},
}

# Same projection for an agent whose metadata carries nothing allowlisted.
_PUBLIC_AGENT_SPARSE = {k: v for k, v in _PUBLIC_AGENT.items() if k != "profile"}

# ``AgentInfo.to_dict()`` — the self/admin record.
_FULL_AGENT = {
    "agent_id": "agent_infer_01",
    "agent_type": "worker",
    "status": "active",
    "capabilities": ["inference", "gpu_compute", "model_serving"],
    "services": [],
    "endpoints": {"http": "http://node2:8107"},
    "metadata": {
        "name": "Inference Agent",
        "reputation": 0.7,
        "version": "1.2.0",
        "message_queue_size": 0,
        "active_collaborations": 2,
    },
    "last_heartbeat": "2026-12-19T10:00:00+00:00",
    "registration_time": "2026-12-19T09:59:00+00:00",
    "load_metrics": {},
    "health_score": 1.0,
    "version": "1.0.0",
    "tags": [],
    "chain_id": "bc-2",
    "island_id": "island-1",
    "identity_address": "0xabc",
    "registered_proof": None,
}


def _run_status(runner, agent, *extra, fmt="table"):
    from aitbc_cli.commands.agent_comm import agent_comm

    client = MagicMock()
    client.get.return_value = {"status": "success", "agent": agent}
    with patch("aitbc_cli.commands.agent_comm._agent_client", return_value=client):
        return runner.invoke(agent_comm, ["status", "--agent-id", "agent_infer_01", *extra], obj=_obj(fmt))


class TestPublicView:
    def test_profile_fields_render_and_absent_fields_are_na(self, runner):
        result = _run_status(runner, _PUBLIC_AGENT)
        assert result.exit_code == 0, result.output
        # server-sent profile values show through
        assert "Inference Agent" in result.output
        assert "0.700" in result.output
        assert "1.2.0" in result.output
        # withheld fields never fabricate values
        assert "0.000" not in result.output
        assert "Message Queue Size" in result.output and "N/A" in result.output
        assert "Active Collaborations" in result.output
        assert "Endpoint" in result.output
        # the view is named
        assert "public (unsigned request)" in result.output

    def test_sparse_public_record_never_prints_zero_reputation(self, runner):
        result = _run_status(runner, _PUBLIC_AGENT_SPARSE)
        assert result.exit_code == 0, result.output
        assert "0.000" not in result.output
        assert "Reputation" in result.output and "N/A" in result.output

    def test_public_record_json_parity(self, runner):
        result = _run_status(runner, _PUBLIC_AGENT_SPARSE, "--format", "json", fmt="json")
        assert result.exit_code == 0, result.output
        rows = {row["Metric"]: row["Value"] for row in json.loads(result.output)}
        assert rows["Reputation"] == "N/A"
        assert rows["Message Queue Size"] == "N/A"
        assert rows["Endpoint"] == "N/A"
        assert rows["View"] == "public (unsigned request)"

    def test_signed_read_of_public_record_says_signed(self, runner):
        from aitbc_cli.commands.agent_comm import agent_comm

        client = MagicMock()
        client.get.return_value = {"status": "success", "agent": _PUBLIC_AGENT}
        with (
            patch("aitbc_cli.commands.agent_comm._agent_client", return_value=client),
            patch("aitbc_cli.utils.agent_signing.load_signing_wallet", return_value=("0xabc", "0x" + "11" * 32)),
        ):
            result = runner.invoke(
                agent_comm,
                ["status", "--agent-id", "agent_infer_01", "--wallet", "w1", "--signing-agent-id", "agent_infer_01"],
                obj=_obj(),
            )
        assert result.exit_code == 0, result.output
        assert "public (signed request)" in result.output


class TestFullViewUnchanged:
    def test_full_record_renders_values_without_view_row(self, runner):
        result = _run_status(runner, _FULL_AGENT)
        assert result.exit_code == 0, result.output
        assert "0.700" in result.output
        assert "http://node2:8107" in result.output
        assert "1.2.0" in result.output
        assert "public (" not in result.output

    def test_full_record_sent_zeros_stay_zero(self, runner):
        """A server-sent 0 is a real value — only absent keys become N/A."""
        result = _run_status(runner, _FULL_AGENT, "--format", "json", fmt="json")
        assert result.exit_code == 0, result.output
        rows = {row["Metric"]: row["Value"] for row in json.loads(result.output)}
        assert rows["Message Queue Size"] == 0
        assert rows["Active Collaborations"] == 2
        assert rows["Reputation"] == "0.700"
        assert "View" not in rows


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
