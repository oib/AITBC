"""#5053 pins — four of the five HTTP bounty tools send field names the server rejects.

The blockchain-rpc bounty endpoints read their fields out of the signed
payload: deploy requires ``bounty_id`` + ``user_address``/``creator_address``
+ ``reward_amount``, submit requires ``submission_id`` + ``user_address``,
verify requires ``submission_id`` + a boolean ``verified``, expire requires
``user_address``. The MCP tools sent invented names instead — ``operator_address``,
``amount``, ``submitter_address``, ``approved`` — and omitted required ids
entirely, so every one of these calls died at the server's 400 checks no
matter how carefully the caller signed. (The ``approved`` field on verify was
worse than useless: the server never reads it, so it silently defaulted to
rejection — see #5052.)

Since the caller signs the exact payload, every signed field must be a tool
parameter — nothing can be invented tool-side after signing.
"""

import sys
from pathlib import Path
from unittest.mock import patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

# aitbc_mcp_server must precede rpc_tools: a circular import chain
# rpc_tools->server->zk_tools->rpc_tools resolves only when the server module
# initializes first; pre-existing on main.
import aitbc_mcp_server  # noqa: E402,F401
import aitbc_mcp_rpc_tools as tools  # noqa: E402


def _captured_body(fn, **kwargs):
    captured = {}

    def fake_write(role, host, service, path, body, dry_run, confirm, auth=None):
        captured.update(body)
        captured["_path"] = path
        return "ok"

    with patch.object(tools, "_http_write_tool", side_effect=fake_write):
        fn(**kwargs)
    return captured


SIG = "0x" + "ab" * 65


def test_deploy_sends_server_fields():
    body = _captured_body(
        tools.deploy_bounty,
        bounty_id="b-1",
        user_address="0x" + "11" * 20,
        reward_amount="36000000",
        signature=SIG,
        dry_run=False,
        confirm=True,
    )
    assert body["bounty_id"] == "b-1"
    assert body["user_address"] == "0x" + "11" * 20
    assert body["reward_amount"] == "36000000"
    assert body["signature"] == SIG
    # the invented names must be gone — the server 400s on their absence,
    # and their presence misleads the caller into thinking they mean something
    assert "operator_address" not in body
    assert "amount" not in body


def test_submit_sends_server_fields():
    body = _captured_body(
        tools.submit_bounty,
        bounty_id="b-1",
        submission_id="s-1",
        user_address="0x" + "22" * 20,
        signature=SIG,
        dry_run=False,
        confirm=True,
    )
    assert body["submission_id"] == "s-1"
    assert body["user_address"] == "0x" + "22" * 20
    assert "submitter_address" not in body


def test_verify_sends_verdict_under_server_name():
    body = _captured_body(
        tools.verify_bounty,
        bounty_id="b-1",
        submission_id="s-1",
        signature=SIG,
        verified=False,
        dry_run=False,
        confirm=True,
    )
    assert body["submission_id"] == "s-1"
    assert body["verified"] is False
    # `approved` was never read by the server — a signed rejection silently
    # defaulted to rejection either way (#5052); the field must not survive
    assert "approved" not in body


def test_dispute_can_carry_submission():
    body = _captured_body(
        tools.dispute_bounty,
        bounty_id="b-1",
        signature=SIG,
        submission_id="s-1",
        reason="plagiarized",
        dry_run=False,
        confirm=True,
    )
    assert body["submission_id"] == "s-1"
    assert body["reason"] == "plagiarized"


def test_expire_sends_user_address():
    body = _captured_body(
        tools.expire_bounty,
        bounty_id="b-1",
        user_address="0x" + "33" * 20,
        signature=SIG,
        dry_run=False,
        confirm=True,
    )
    assert body["user_address"] == "0x" + "33" * 20


def test_paths_unchanged():
    """Control: only the bodies were wrong — the route spellings were and
    remain correct."""
    body = _captured_body(
        tools.expire_bounty,
        bounty_id="b-9",
        user_address="0x" + "33" * 20,
        signature=SIG,
        dry_run=False,
        confirm=True,
    )
    assert body["_path"] == "bounty/b-9/expire"


@pytest.mark.parametrize("field", ["deadline_height", "memo"])
def test_deploy_optional_passthroughs(field):
    body = _captured_body(
        tools.deploy_bounty,
        bounty_id="b-1",
        user_address="0x" + "11" * 20,
        reward_amount="36000000",
        signature=SIG,
        dry_run=False,
        confirm=True,
        **{field: 7 if field == "deadline_height" else "x"},
    )
    assert body[field] == (7 if field == "deadline_height" else "x")
