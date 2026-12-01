"""#3411 pins: ``COIN_AUTOMATIC_APPROVAL_AMOUNT`` is an AIT amount, not base units.

The strategy compared the request's compute-units ``amount`` against a raw
``int(env)`` default of 1000 — ~0.0000278 AIT — so every real repeat request
exceeded the threshold, and a decimal value like ``2.5`` crashed ``int()``.
The sibling faucet knobs (``COIN_REQUEST_AUTO_APPROVE_MAX`` and friends)
already parse decimal AIT via ``ait_to_units``; this knob now does too.
"""

from __future__ import annotations

import os

import pytest

os.environ.setdefault("SECRET_KEY", "test-secret-key")
os.environ.setdefault("JWT_SECRET", "test-secret-for-agent-coordinator-tests" * 2)

pytest.importorskip("fastapi", reason="agent-coordinator app dependencies not installed")

from agent_app.services.approval.automatic_approval import (  # noqa: E402
    DEFAULT_AUTO_APPROVAL_AMOUNT,
    AutomaticApprovalStrategy,
)

from aitbc.utils.units import ait_to_units  # noqa: E402

ENV_VAR = "COIN_AUTOMATIC_APPROVAL_AMOUNT"


@pytest.fixture
def island_member(monkeypatch):
    monkeypatch.setattr(
        "agent_app.services.approval.automatic_approval.get_island_members",
        lambda: {"sender-1"},
    )


def _request(amount_units: int, sender: str = "sender-1") -> dict:
    return {"sender": sender, "amount": amount_units, "wallet_address": "0xW"}


def test_default_threshold_is_3_ait_in_units(island_member, monkeypatch):
    """Unchanged-env default now means 3 AIT — a real repeat grant fits."""
    monkeypatch.delenv(ENV_VAR, raising=False)
    s = AutomaticApprovalStrategy("http://x", "agent")
    assert s.max_auto_amount == DEFAULT_AUTO_APPROVAL_AMOUNT == ait_to_units(3)
    decision = s.approve(_request(ait_to_units(3)))
    assert decision["approved"] is True


def test_env_decimal_ait_parses_instead_of_crashing(island_member, monkeypatch):
    """``2.5`` crashed int() before; it now means 2.5 AIT in units."""
    monkeypatch.setenv(ENV_VAR, "2.5")
    s = AutomaticApprovalStrategy("http://x", "agent")
    assert s.max_auto_amount == ait_to_units(2.5)
    assert s.approve(_request(ait_to_units(2.5)))["approved"] is True
    assert s.approve(_request(ait_to_units(2.5) + 1))["approved"] is False


def test_env_zero_disables_repeat_auto_approval(island_member, monkeypatch):
    monkeypatch.setenv(ENV_VAR, "0")
    s = AutomaticApprovalStrategy("http://x", "agent")
    assert s.max_auto_amount == 0
    assert s.approve(_request(ait_to_units(0.001)))["approved"] is False


def test_env_malformed_falls_back_to_default(island_member, monkeypatch):
    monkeypatch.setenv(ENV_VAR, "not-a-number")
    s = AutomaticApprovalStrategy("http://x", "agent")
    assert s.max_auto_amount == DEFAULT_AUTO_APPROVAL_AMOUNT


def test_reason_strings_report_ait_not_raw_units(island_member, monkeypatch):
    monkeypatch.delenv(ENV_VAR, raising=False)
    s = AutomaticApprovalStrategy("http://x", "agent")
    rejected = s.approve(_request(ait_to_units(10)))
    assert rejected["approved"] is False
    assert "10" in rejected["reason"] and "AIT" in rejected["reason"]
    approved = s.approve(_request(ait_to_units(1)))
    assert "AIT" in approved["reason"]
