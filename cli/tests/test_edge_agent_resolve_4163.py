"""EDGE-SERVE-AGENT-RESOLVE-AMBIGUITY-1 (#4163) — wallet→agent auto-resolution.

Several agents can be bound to one wallet across the mixed
coordinator/agent-coordinator registries; the old scan returned only the
first match, and when that agent minted a JWT whose ``wallet`` claim
differed from the signing wallet the edge answered a bare 402. The CLI now
tries every wallet-bound candidate and accepts only a token whose ``wallet``
claim matches the signing wallet, surfacing skips instead of failing blind.
"""

from __future__ import annotations

import base64
import json
from unittest.mock import MagicMock, patch

import pytest
from click.testing import CliRunner

from aitbc_cli.commands import edge as edge_mod
from aitbc_cli.utils.agent_signing import find_agents_by_identity

WALLET_ADDR = "0x" + "ab" * 20
OTHER_ADDR = "0x" + "ff" * 20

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


@pytest.fixture
def runner():
    return CliRunner()


def _jwt(wallet: str | None) -> str:
    """JWT-shaped token ``jwt_claims`` can decode (signature not verified)."""

    def seg(data: dict) -> str:
        return base64.urlsafe_b64encode(json.dumps(data).encode()).decode().rstrip("=")

    payload = {"wallet": wallet} if wallet is not None else {}
    return f"{seg({'alg': 'none'})}.{seg(payload)}.c2ln"


def _resp(body=None):
    r = MagicMock()
    r.status_code = 200
    r.json.return_value = body if body is not None else {"success": True, "request_id": "req-1"}
    r.raise_for_status = MagicMock()
    return r


def _invoke(runner, argv):
    client = MagicMock()
    client.post.return_value = _resp()
    with patch.object(edge_mod, "get_edge_client", return_value=client) as gc:
        result = runner.invoke(edge_mod.edge, argv, obj={"output_format": "table"})
    return result, gc, client


def _wallet_patch():
    return patch.object(edge_mod, "load_signing_wallet", return_value=(WALLET_ADDR, "pk"))


def _scan_patch(agent_ids):
    return patch.object(edge_mod, "find_agents_by_identity", return_value=list(agent_ids))


def _binding_patch():
    return patch.object(edge_mod, "check_registry_binding", return_value=None)


def _client_patch():
    return patch.object(edge_mod, "AITBCHTTPClient")


class TestMultiCandidateResolution:
    def test_wrong_wallet_candidate_skipped_for_matching_one(self, runner):
        """The #4163 repro: first scan hit mints a JWT bound to another wallet;
        the second candidate mints the correct one — submit must succeed."""
        wrong_jwt = _jwt(OTHER_ADDR)
        right_jwt = _jwt(WALLET_ADDR)
        login = MagicMock(side_effect=lambda _c, agent_id, *_a: wrong_jwt if agent_id == "agent-wrong" else right_jwt)
        with (
            _wallet_patch(),
            _scan_patch(["agent-wrong", "agent-right"]),
            _binding_patch(),
            patch.object(edge_mod, "agent_login_token", login),
            _client_patch(),
        ):
            result, gc, _ = _invoke(runner, BASE_ARGV + ["--wallet", "payer"])
        assert result.exit_code == 0, result.output
        assert login.call_count == 2
        gc.assert_called_once_with(agent_token=right_jwt)
        # the skip is surfaced, not silent
        assert "agent-wrong" in result.output

    def test_all_candidates_mismatched_aborts_with_detail(self, runner):
        login = MagicMock(return_value=_jwt(OTHER_ADDR))
        with (
            _wallet_patch(),
            _scan_patch(["agent-a", "agent-b"]),
            _binding_patch(),
            patch.object(edge_mod, "agent_login_token", login),
            _client_patch(),
        ):
            result, gc, _ = _invoke(runner, BASE_ARGV + ["--wallet", "payer"])
        assert result.exit_code != 0
        assert "Agent auth unavailable" in result.output
        assert OTHER_ADDR in result.output
        gc.assert_not_called()

    def test_single_candidate_mismatched_wallet_aborts(self, runner):
        """Explicit --agent-id gets the same wallet-claim verification — the
        bare 402 it used to produce is now a loud CLI refusal."""
        with (
            _wallet_patch(),
            _scan_patch([]),
            _binding_patch(),
            patch.object(edge_mod, "agent_login_token", return_value=_jwt(OTHER_ADDR)),
            _client_patch(),
        ):
            result, gc, _ = _invoke(runner, BASE_ARGV + ["--wallet", "payer", "--agent-id", "agent-x"])
        assert result.exit_code != 0
        assert "Agent auth unavailable" in result.output
        gc.assert_not_called()

    def test_jwt_without_wallet_claim_keeps_legacy_accept(self, runner):
        """Older coordinators mint claim-less tokens; edge enforces its own
        policy downstream, so absence is not a mismatch."""
        legacy = _jwt(None)
        with (
            _wallet_patch(),
            _scan_patch(["agent-1"]),
            _binding_patch(),
            patch.object(edge_mod, "agent_login_token", return_value=legacy),
            _client_patch(),
        ):
            result, gc, _ = _invoke(runner, BASE_ARGV + ["--wallet", "payer"])
        assert result.exit_code == 0, result.output
        gc.assert_called_once_with(agent_token=legacy)

    def test_login_failure_on_first_candidate_tries_next(self, runner):
        """A candidate whose login endpoint refuses must not end the scan —
        the next wallet-bound agent may still mint."""
        right_jwt = _jwt(WALLET_ADDR)
        login = MagicMock(side_effect=[None, right_jwt])
        with (
            _wallet_patch(),
            _scan_patch(["agent-dead", "agent-live"]),
            _binding_patch(),
            patch.object(edge_mod, "agent_login_token", login),
            _client_patch(),
        ):
            result, gc, _ = _invoke(runner, BASE_ARGV + ["--wallet", "payer"])
        assert result.exit_code == 0, result.output
        gc.assert_called_once_with(agent_token=right_jwt)


class _FakeDiscoverClient:
    """Minimal /v1/agents/discover stub for find_agents_by_identity."""

    def __init__(self, agents):
        self._agents = agents

    def post(self, path, json=None):
        assert path == "/v1/agents/discover"
        return {"agents": self._agents}


def _agent(agent_id, identity):
    return {"agent_id": agent_id, "identity_address": identity}


class TestFindAgentsByIdentity:
    def test_returns_all_wallet_bound_agents_in_order(self):
        client = _FakeDiscoverClient(
            [
                _agent("agent-a", WALLET_ADDR),
                _agent("agent-other", OTHER_ADDR),
                _agent("agent-b", WALLET_ADDR.upper().replace("0X", "0x")),
                {"agent_id": "agent-unbound"},
            ]
        )
        assert find_agents_by_identity(client, WALLET_ADDR) == ["agent-a", "agent-b"]

    def test_no_match_returns_empty_list(self):
        client = _FakeDiscoverClient([_agent("agent-other", OTHER_ADDR)])
        assert find_agents_by_identity(client, WALLET_ADDR) == []

    def test_scan_failure_non_strict_returns_empty(self):
        class _Boom:
            def post(self, *_a, **_k):
                raise RuntimeError("down")

        assert find_agents_by_identity(_Boom(), WALLET_ADDR) == []
