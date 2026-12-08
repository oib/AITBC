"""#4420 pins — /health exposes the paid-compute payment policy state.

Before the fix, a shop node missing EDGE_ESCROW_PROVIDER_WALLET /
EDGE_MIN_ESCROW_AIT looked perfectly healthy on /health while every paid
/v1/serve/requests returned 503 "Edge payment policy is not configured".
The health payload now carries ``payment_policy`` — configured /
unconfigured / disabled — without ever exposing the provider wallet.
"""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path

import pytest

import aitbc_edge.main as edge_main


@pytest.fixture
def payment_settings(monkeypatch):
    """Point the module-level settings at a controllable stub."""
    stub = edge_main.settings.model_copy()
    monkeypatch.setattr(edge_main, "settings", stub)
    return stub


def test_health_reports_unconfigured_when_keys_missing(payment_settings) -> None:
    payment_settings.require_payment_verification = True
    payment_settings.edge_escrow_provider_wallet = None
    payment_settings.edge_min_escrow_ait = None

    body = edge_main.health_check()

    assert body["payment_policy"] == "unconfigured"
    assert body["status"] == "healthy"


def test_health_reports_unconfigured_when_only_minimum_missing(payment_settings) -> None:
    payment_settings.require_payment_verification = True
    payment_settings.edge_escrow_provider_wallet = "0x" + "ab" * 20
    payment_settings.edge_min_escrow_ait = None

    assert edge_main.health_check()["payment_policy"] == "unconfigured"


def test_health_reports_configured_when_both_keys_set(payment_settings) -> None:
    payment_settings.require_payment_verification = True
    payment_settings.edge_escrow_provider_wallet = "0x" + "cd" * 20
    payment_settings.edge_min_escrow_ait = Decimal("0.001")

    assert edge_main.health_check()["payment_policy"] == "configured"


def test_health_reports_disabled_when_verification_off(payment_settings) -> None:
    payment_settings.require_payment_verification = False
    payment_settings.edge_escrow_provider_wallet = None
    payment_settings.edge_min_escrow_ait = None

    assert edge_main.health_check()["payment_policy"] == "disabled"


def test_health_never_exposes_provider_wallet(payment_settings) -> None:
    provider = "0x" + "ef" * 20
    payment_settings.require_payment_verification = True
    payment_settings.edge_escrow_provider_wallet = provider
    payment_settings.edge_min_escrow_ait = Decimal("0.001")

    body = edge_main.health_check()

    assert provider not in body.values()
    assert provider.lower() not in str(body).lower()


def test_env_example_documents_payment_policy_keys() -> None:
    example = Path(edge_main.__file__).resolve().parents[2] / "edge.env.example"
    text = example.read_text()
    assert "EDGE_ESCROW_PROVIDER_WALLET" in text
    assert "EDGE_MIN_ESCROW_AIT" in text


def test_env_example_documents_agent_jwt_verify_extra() -> None:
    """#4470: wallet-bound agent JWTs are signed by the agent-coordinator's
    scoped secret — without it in JWT_SECRET_VERIFY_EXTRA every paid
    wallet-bound request 401s before the payment check runs."""
    example = Path(edge_main.__file__).resolve().parents[2] / "edge.env.example"
    text = example.read_text()
    assert "JWT_SECRET_VERIFY_EXTRA" in text
    assert "JWT_SECRET_AGENT_COORDINATOR" in text
