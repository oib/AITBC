"""EDGE-SERVE-PAID-CLI-GAP-1 (#4101) — ``edge serve submit-request --wallet``.

Paid compute (``EDGE_REQUIRE_PAYMENT_VERIFICATION``) demands a wallet-bound
agent JWT — the ``user["wallet"]`` claim only exists on tokens minted by the
agent-coordinator login endpoint. Before #4101 the command sent only the
stored admin/client credential and paid requests 403'd with no CLI recourse
(the S60 workaround was a hand-rolled POST). These tests pin the new
``--wallet``/``--agent-id``/``--password-*`` options: the agent-session mint
path, wallet→agent registry resolution, loud failure on an explicit wallet
that cannot mint, and the unchanged admin path when no wallet is configured.
"""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest
from click.testing import CliRunner

from aitbc_cli.commands import edge as edge_mod


@pytest.fixture
def runner():
    return CliRunner()


WALLET_ADDR = "0x" + "ab" * 20

BASE_ARGV = [
    "serve",
    "submit-request",
    "--gpu-id",
    "gpu-1",
    "--model-name",
    "m1",
    "--input-data",
    '{"x": 1}',
    "--job-id",
    "job-1",
]


def _resp(body=None):
    r = MagicMock()
    r.status_code = 200
    r.json.return_value = body if body is not None else {"success": True, "request_id": "req-1"}
    r.raise_for_status = MagicMock()
    return r


def _invoke(runner, argv, edge_client=None):
    client = edge_client or MagicMock()
    client.post.return_value = _resp()
    with patch.object(edge_mod, "get_edge_client", return_value=client) as gc:
        result = runner.invoke(edge_mod.edge, argv, obj={"output_format": "table"})
    return result, gc, client


def _mint_patches(agent_id="agent-1", token="agent-jwt"):
    """Stub the whole wallet→agent→JWT chain at the edge.py seams."""
    return (
        patch.object(edge_mod, "load_signing_wallet", return_value=(WALLET_ADDR, "pk")),
        patch.object(edge_mod, "find_agents_by_identity", return_value=[agent_id] if agent_id else []),
        patch.object(edge_mod, "check_registry_binding", return_value=None),
        patch.object(edge_mod, "agent_login_token", return_value=token),
        patch.object(edge_mod, "AITBCHTTPClient"),
    )


class TestAgentTokenMint:
    def test_wallet_mints_agent_jwt_and_sends_it(self, runner):
        p = _mint_patches()
        with p[0], p[1], p[2], p[3], p[4]:
            result, gc, client = _invoke(runner, BASE_ARGV + ["--wallet", "payer"])
        assert result.exit_code == 0, result.output
        gc.assert_called_once_with(agent_token="agent-jwt")
        # the paid-compute credential is the agent JWT, not the admin token
        assert client.post.call_args.args[0] == "/v1/serve/requests"

    def test_explicit_agent_id_skips_registry_resolution(self, runner):
        p = _mint_patches(agent_id=None)
        with p[0], p[1] as find, p[2], p[3] as login, p[4]:
            result, gc, _ = _invoke(runner, BASE_ARGV + ["--wallet", "payer", "--agent-id", "agent-9"])
        assert result.exit_code == 0, result.output
        find.assert_not_called()
        login.assert_called_once()
        assert login.call_args.args[1] == "agent-9"
        gc.assert_called_once_with(agent_token="agent-jwt")

    def test_no_agent_bound_aborts(self, runner):
        p = _mint_patches(agent_id=None)
        with p[0], p[1], p[2], p[3], p[4]:
            result, gc, _ = _invoke(runner, BASE_ARGV + ["--wallet", "payer"])
        assert result.exit_code != 0
        assert "No agent is registered to wallet" in result.output
        gc.assert_not_called()

    def test_binding_error_aborts(self, runner):
        p = _mint_patches()
        with p[0], p[1], patch.object(edge_mod, "check_registry_binding", return_value="not bound"), p[3], p[4]:
            result, gc, _ = _invoke(runner, BASE_ARGV + ["--wallet", "payer"])
        assert result.exit_code != 0
        assert "Agent auth unavailable" in result.output
        gc.assert_not_called()

    def test_login_failure_aborts_loudly(self, runner):
        """An explicit --wallet that cannot mint must not degrade to the
        admin token — that path is exactly the 403 this row fixes."""
        p = _mint_patches(token=None)
        with p[0], p[1], p[2], p[3], p[4]:
            result, gc, _ = _invoke(runner, BASE_ARGV + ["--wallet", "payer"])
        assert result.exit_code != 0
        assert "did not issue a token" in result.output
        gc.assert_not_called()

    def test_no_wallet_keeps_admin_path(self, runner):
        with patch.object(edge_mod, "load_signing_wallet", return_value=None):
            result, gc, _ = _invoke(runner, BASE_ARGV)
        assert result.exit_code == 0, result.output
        gc.assert_called_once_with(agent_token=None)


class TestGetEdgeClientToken:
    def test_agent_token_becomes_bearer_header(self):
        client = edge_mod.get_edge_client(agent_token="agent-jwt")
        try:
            assert client.headers["authorization"] == "Bearer agent-jwt"
        finally:
            client.close()

    def test_no_token_uses_admin_headers(self):
        with patch.object(edge_mod, "_edge_auth_headers", return_value={"Authorization": "Bearer admin"}):
            client = edge_mod.get_edge_client()
        try:
            assert client.headers["authorization"] == "Bearer admin"
        finally:
            client.close()
