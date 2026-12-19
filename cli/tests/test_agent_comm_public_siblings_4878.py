"""#4878: ``agent-comm list``/``discover``/``network`` on the public record view.

#4874 fixed ``status``; the sibling reads hit the same #3131 directory
projection — allowlisted metadata under ``profile``, no ``endpoints``, and
``identity_verified`` marking the reduced record. Before this fix the row
commands still rendered absent fields as real values: ``list``/``discover``
printed a fabricated ``0.50`` reputation (and ``1.0.0`` version /
empty endpoint on discover), and ``network`` let absent reputations drag
``Average Reputation`` toward 0 while hardcoding collaboration/message
counters the server never sends. Absent must render ``N/A``, ``profile``
is the metadata source, and the output names the view.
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
_PUBLIC_AGENT_SPARSE["agent_id"] = "agent_sparse_02"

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


def _client(agents):
    client = MagicMock()
    client.post.return_value = {"agents": agents}
    return client


def _run(runner, argv, agents, fmt="table"):
    from aitbc_cli.commands.agent_comm import agent_comm

    client = _client(agents)
    with patch("aitbc_cli.commands.agent_comm._agent_client", return_value=client):
        return runner.invoke(agent_comm, argv, obj=_obj(fmt))


class TestListPublicView:
    def test_profile_fields_render_and_view_named(self, runner):
        result = _run(runner, ["list"], [_PUBLIC_AGENT])
        assert result.exit_code == 0, result.output
        assert "Inference Agent" in result.output
        assert "0.700" in result.output
        assert "public (unsigned request)" in result.output

    def test_sparse_public_record_never_prints_fabricated_values(self, runner):
        result = _run(runner, ["list"], [_PUBLIC_AGENT_SPARSE])
        assert result.exit_code == 0, result.output
        assert "0.50" not in result.output
        assert "0.500" not in result.output
        assert "N/A" in result.output
        assert "public (unsigned request)" in result.output

    def test_list_json_parity(self, runner):
        result = _run(runner, ["list", "--format", "json"], [_PUBLIC_AGENT_SPARSE], fmt="json")
        assert result.exit_code == 0, result.output
        rows = json.loads(result.output)
        assert rows[0]["Reputation"] == "N/A"
        assert rows[0]["Name"] == "N/A"
        assert rows[0]["View"] == "public (unsigned request)"

    def test_list_full_record_has_no_view(self, runner):
        result = _run(runner, ["list", "--format", "json"], [_FULL_AGENT], fmt="json")
        assert result.exit_code == 0, result.output
        rows = json.loads(result.output)
        assert rows[0]["Reputation"] == "0.700"
        assert rows[0]["Name"] == "Inference Agent"
        assert "View" not in rows[0]


class TestDiscoverPublicView:
    def test_public_record_endpoint_and_sparse_fields_are_na(self, runner):
        result = _run(runner, ["discover", "--chain-id", "bc-2"], [_PUBLIC_AGENT_SPARSE])
        assert result.exit_code == 0, result.output
        # withheld fields never fabricate values
        assert "0.50" not in result.output
        assert "1.0.0" not in result.output
        assert "N/A" in result.output
        assert "public (unsigned request)" in result.output

    def test_discover_profile_values_render(self, runner):
        result = _run(runner, ["discover", "--chain-id", "bc-2"], [_PUBLIC_AGENT])
        assert result.exit_code == 0, result.output
        assert "Inference Agent" in result.output
        assert "0.700" in result.output
        assert "1.2.0" in result.output

    def test_discover_json_parity(self, runner):
        result = _run(runner, ["discover", "--chain-id", "bc-2", "--format", "json"], [_PUBLIC_AGENT_SPARSE], fmt="json")
        assert result.exit_code == 0, result.output
        rows = json.loads(result.output)
        assert rows[0]["Reputation"] == "N/A"
        assert rows[0]["Version"] == "N/A"
        assert rows[0]["Endpoint"] == "N/A"
        assert rows[0]["View"] == "public (unsigned request)"

    def test_discover_full_record_renders_endpoint_without_view(self, runner):
        result = _run(runner, ["discover", "--chain-id", "bc-2", "--format", "json"], [_FULL_AGENT], fmt="json")
        assert result.exit_code == 0, result.output
        rows = json.loads(result.output)
        assert rows[0]["Endpoint"] == "http://node2:8107"
        assert rows[0]["Version"] == "1.2.0"
        assert "View" not in rows[0]


class TestNetworkPublicView:
    def _metrics(self, result):
        doc = json.loads(result.output)
        return {row["Metric"]: row["Value"] for row in doc["metrics"]}

    def test_average_reputation_skips_records_without_the_field(self, runner):
        # One public agent carries profile.reputation=0.7, the sparse one
        # carries none — the mean is 0.700, not dragged to 0.350 by a
        # fabricated zero.
        result = _run(
            runner,
            ["network", "--format", "json"],
            [_PUBLIC_AGENT, _PUBLIC_AGENT_SPARSE],
            fmt="json",
        )
        assert result.exit_code == 0, result.output
        metrics = self._metrics(result)
        assert metrics["Average Reputation"] == "0.700"
        assert metrics["View"] == "public (unsigned request)"

    def test_no_reputation_anywhere_is_na_not_zero(self, runner):
        result = _run(runner, ["network", "--format", "json"], [_PUBLIC_AGENT_SPARSE], fmt="json")
        assert result.exit_code == 0, result.output
        metrics = self._metrics(result)
        assert metrics["Average Reputation"] == "N/A"
        assert "0.000" not in result.output

    def test_unsent_counters_are_na_not_fabricated_zero(self, runner):
        result = _run(runner, ["network", "--format", "json"], [_PUBLIC_AGENT], fmt="json")
        assert result.exit_code == 0, result.output
        metrics = self._metrics(result)
        for key in ("Total Collaborations", "Active Collaborations", "Total Messages", "Queued Messages"):
            assert metrics[key] == "N/A"

    def test_network_table_names_the_view(self, runner):
        result = _run(runner, ["network"], [_PUBLIC_AGENT])
        assert result.exit_code == 0, result.output
        assert "public (unsigned request)" in result.output

    def test_full_records_have_no_view_row(self, runner):
        result = _run(runner, ["network", "--format", "json"], [_FULL_AGENT], fmt="json")
        assert result.exit_code == 0, result.output
        metrics = self._metrics(result)
        assert "View" not in metrics
        assert metrics["Average Reputation"] == "0.700"


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
