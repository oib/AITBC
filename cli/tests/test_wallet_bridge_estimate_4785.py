"""Tests for ``aitbc wallet bridge estimate`` (CLI-BRIDGE-WITHDRAW-ESTIMATE-1)
— the read-only quote behind S59 step B1. The HTTP client is mocked; the
tests pin the route/body contract, --hub-url plumbing, and the abort paths.
"""

import json
from unittest import mock

import pytest
from click.testing import CliRunner

import aitbc_cli.commands.wallet.bridge as bridge_mod
from aitbc_cli.commands.wallet.bridge import estimate
from aitbc_cli.utils.error_handling import NetworkError


@pytest.fixture
def runner():
    return CliRunner()


_ESTIMATE_DOC = {
    "status": "ready",
    "ait_amount": "10",
    "eth_address": "0x" + "ab" * 20,
    "fee_ait": "0.005",
    "net_ait": "9.995",
    "eth_amount": "0.00041458",
    "eth_usd_price": "2500.00",
    "ait_usd_price": "0.10",
}


def _fake_client(doc=_ESTIMATE_DOC):
    client = mock.Mock()
    client.base_url = "http://localhost:8108"
    client.post.return_value = doc
    return client


class TestEstimate:
    def test_posts_estimate_route_and_prints(self, runner):
        client = _fake_client()
        with mock.patch.object(bridge_mod, "_hub_bridge_client", return_value=client):
            result = runner.invoke(
                estimate,
                obj={"output_format": "json"},
                args=["--amount", "10", "--eth-address", "0x" + "ab" * 20],
            )
        assert result.exit_code == 0, result.output
        client.post.assert_called_once_with(
            "/v1/bridge/withdraw/estimate",
            json={"ait_amount": "10", "eth_address": "0x" + "ab" * 20},
        )
        body = json.loads(result.output)
        assert body["status"] == "ready"
        assert body["eth_amount"] == "0.00041458"
        assert body["fee_ait"] == "0.005"
        assert body["backend"] == "http://localhost:8108"

    def test_hub_url_reaches_client_constructor(self, runner):
        """--hub-url must hit the hub's bare origin — same normalization the
        other bridge reads pin (SELL-59-FINDINGS-1)."""
        client = _fake_client()
        with mock.patch.object(bridge_mod, "AITBCHTTPClient", return_value=client) as ctor:
            result = runner.invoke(
                estimate,
                obj={"output_format": "json"},
                args=[
                    "--amount",
                    "10",
                    "--eth-address",
                    "0x" + "ab" * 20,
                    "--hub-url",
                    "https://hub.example.net/wallet",
                ],
            )
        assert result.exit_code == 0, result.output
        assert ctor.call_args.kwargs["base_url"] == "https://hub.example.net"
        assert ctor.call_args.kwargs["api_key"] is None

    def test_http_error_aborts_with_detail(self, runner):
        client = mock.Mock()
        client.post.side_effect = NetworkError("POST request failed: 400 Client Error: Minimum withdrawal is 0.01 AIT")
        with mock.patch.object(bridge_mod, "_hub_bridge_client", return_value=client):
            result = runner.invoke(
                estimate,
                obj={"output_format": "table"},
                args=["--amount", "0.001", "--eth-address", "0x" + "ab" * 20],
            )
        assert result.exit_code != 0
        assert "Minimum withdrawal is 0.01 AIT" in result.output

    def test_transport_error_aborts(self, runner):
        client = mock.Mock()
        client.post.side_effect = RuntimeError("connection refused")
        with mock.patch.object(bridge_mod, "_hub_bridge_client", return_value=client):
            result = runner.invoke(
                estimate,
                obj={"output_format": "table"},
                args=["--amount", "10", "--eth-address", "0x" + "ab" * 20],
            )
        assert result.exit_code != 0
        assert "Failed to estimate withdrawal" in result.output

    def test_non_ready_status_aborts(self, runner):
        client = _fake_client({"status": "error", "error": "price feed unavailable"})
        with mock.patch.object(bridge_mod, "_hub_bridge_client", return_value=client):
            result = runner.invoke(
                estimate,
                obj={"output_format": "table"},
                args=["--amount", "10", "--eth-address", "0x" + "ab" * 20],
            )
        assert result.exit_code != 0
        assert "price feed unavailable" in result.output
