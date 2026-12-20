"""#4956: the grant payout lifecycle needs CLI commands and an admin credential.

The coordinator gates ``process``/``approve-milestone``/``disburse`` behind
admin-role JWTs (AdminDep, #4171/#4213) and the milestone routes had no CLI
surface at all — S67's disburse leg could not play end to end. These pins
cover the new commands' routes/payloads, the ``credential="admin"``
resolution on the admin-gated trio, the 401/403 admin hint, and that the
applicant-side commands keep the default client credential.
"""

from __future__ import annotations

import json

import pytest
from click.testing import CliRunner

import aitbc_cli.commands.grant as grant_mod
from aitbc.exceptions import NetworkError
from aitbc_cli.commands.grant import approve_milestone, disburse, grant, milestone_create, milestone_list, process


class _Client:
    def __init__(self, post_result=None, get_result=None, post_exc=None):
        self.posts: list[tuple[str, dict | None]] = []
        self.gets: list[tuple[str, dict | None]] = []
        self._post_result = post_result if post_result is not None else {"id": "g1", "status": "approved"}
        self._get_result = get_result if get_result is not None else []
        self._post_exc = post_exc

    def post(self, path, json=None):
        self.posts.append((path, json))
        if self._post_exc is not None:
            raise self._post_exc
        return self._post_result

    def get_json(self, path, params=None):
        self.gets.append((path, params))
        return self._get_result

    def close(self):
        pass


@pytest.fixture
def runner():
    return CliRunner()


@pytest.fixture
def creds(monkeypatch):
    """Capture the credential slot each command resolves."""
    seen: list[str] = []

    def fake_kwargs(explicit, config_key, **kw):
        seen.append(kw.get("credential", "client"))
        return {}

    monkeypatch.setattr(grant_mod, "auth_client_kwargs", fake_kwargs)
    monkeypatch.setattr(
        grant_mod,
        "get_config",
        lambda: type("Cfg", (), {"coordinator_api_url": "http://coord:8203", "api_key": None})(),
    )
    return seen


def _patch_client(monkeypatch, client):
    monkeypatch.setattr(grant_mod, "AITBCHTTPClient", lambda *a, **kw: client)


def test_process_posts_and_uses_admin_credential(runner, monkeypatch, creds):
    client = _Client(post_result={"id": "g1", "status": "approved"})
    _patch_client(monkeypatch, client)
    result = runner.invoke(process, ["--grant-id", "g1"], obj={})
    assert result.exit_code == 0, result.output
    assert client.posts == [("/v1/grants/g1/process", None)]
    assert creds == ["admin"]


def test_approve_milestone_posts_and_uses_admin_credential(runner, monkeypatch, creds):
    client = _Client(post_result={"id": "m1", "status": "approved"})
    _patch_client(monkeypatch, client)
    result = runner.invoke(approve_milestone, ["--grant-id", "g1", "--milestone-id", "m1"], obj={})
    assert result.exit_code == 0, result.output
    assert client.posts == [("/v1/grants/g1/milestones/m1/approve", None)]
    assert creds == ["admin"]


def test_disburse_uses_admin_credential_and_requires_milestone(runner, monkeypatch, creds):
    client = _Client(post_result={"id": "g1", "status": "active"})
    _patch_client(monkeypatch, client)
    result = runner.invoke(disburse, ["--grant-id", "g1", "--milestone-id", "m1"], obj={})
    assert result.exit_code == 0, result.output
    # --amount is no longer sent: the milestone's approved amount is authoritative.
    assert client.posts == [("/v1/grants/g1/disburse", {"milestone_id": "m1"})]
    assert creds == ["admin"]


def test_disburse_without_milestone_id_is_a_usage_error(runner):
    result = runner.invoke(disburse, ["--grant-id", "g1"], obj={})
    assert result.exit_code != 0
    assert "milestone-id" in result.output


def test_disburse_amount_flag_warns_ignored(runner, monkeypatch):
    client = _Client()
    _patch_client(monkeypatch, client)
    result = runner.invoke(disburse, ["--grant-id", "g1", "--milestone-id", "m1", "--amount", "5"], obj={})
    assert result.exit_code == 0, result.output
    assert "--amount is ignored" in result.output


def test_admin_403_surfaces_credential_hint(runner, monkeypatch):
    exc = NetworkError(
        "POST request failed: 403 Client Error: Forbidden for url: http://coord/v1/grants/g1/disburse: Role required"
    )
    _patch_client(monkeypatch, _Client(post_exc=exc))
    result = runner.invoke(disburse, ["--grant-id", "g1", "--milestone-id", "m1"], obj={})
    assert result.exit_code != 0
    assert "admin-role credential" in result.output
    assert "ADMIN_WALLET_ADDRESSES" in result.output


def test_admin_401_surfaces_credential_hint(runner, monkeypatch):
    exc = NetworkError("GET request failed: 401 Client Error: Unauthorized for url: http://coord/x")
    _patch_client(monkeypatch, _Client(post_exc=exc))
    result = runner.invoke(process, ["--grant-id", "g1"], obj={})
    assert result.exit_code != 0
    assert "admin-role credential" in result.output


def test_milestone_create_posts_payload(runner, monkeypatch, creds):
    client = _Client(post_result={"id": "m1", "status": "pending", "amount": "250"})
    _patch_client(monkeypatch, client)
    result = runner.invoke(
        milestone_create,
        [
            "--grant-id",
            "g1",
            "--title",
            "Phase 1",
            "--amount",
            "250",
            "--due-date",
            "2026-12-31",
        ],
        obj={},
    )
    assert result.exit_code == 0, result.output
    assert client.posts == [
        (
            "/v1/grants/g1/milestones",
            {"title": "Phase 1", "description": "", "amount": "250", "due_date": "2026-12-31"},
        )
    ]
    # applicant-side route: default client credential, not admin
    assert creds == ["client"]


def test_milestone_list_uses_array_safe_get_json(runner, monkeypatch, creds):
    milestones = [{"id": "m1", "grant_id": "g1", "status": "pending"}]
    client = _Client(get_result=milestones)
    _patch_client(monkeypatch, client)
    result = runner.invoke(milestone_list, ["--grant-id", "g1", "--format", "json"], obj={})
    assert result.exit_code == 0, result.output
    assert client.gets == [("/v1/grants/g1/milestones", None)]
    assert json.loads(result.output) == milestones
    assert creds == ["client"]


def test_applicant_commands_keep_client_credential(runner, monkeypatch, creds):
    """create/vote/list must not start preferring the admin slot."""
    client = _Client(post_result={"id": "g1"}, get_result=[])
    _patch_client(monkeypatch, client)
    assert runner.invoke(grant, ["create", "--title", "T", "--requested-amount", "10"], obj={}).exit_code == 0
    assert runner.invoke(grant, ["list"], obj={}).exit_code == 0
    assert runner.invoke(grant, ["vote", "--grant-id", "g1", "--vote", "for"], obj={}).exit_code == 0
    assert creds == ["client", "client", "client"]
