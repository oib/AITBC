"""#4060: ``GOVERNANCE_AUTH_ENABLED=false`` requires ``GOVERNANCE_ALLOW_AUTH_DISABLED=1``.

Same two-flag guard as the wallet's ``WALLET_ALLOW_AUTH_DISABLED`` (#3305).
This Settings class carries ``env_prefix="governance_"``, so the disable flag
is ``GOVERNANCE_AUTH_ENABLED``.
"""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from governance_service.config import Settings


def test_auth_disabled_refused_without_allow_flag(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GOVERNANCE_AUTH_ENABLED", "false")
    monkeypatch.delenv("GOVERNANCE_ALLOW_AUTH_DISABLED", raising=False)
    with pytest.raises(ValidationError, match="GOVERNANCE_ALLOW_AUTH_DISABLED"):
        Settings(_env_file=None)


def test_auth_disabled_allowed_with_allow_flag(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GOVERNANCE_AUTH_ENABLED", "false")
    monkeypatch.setenv("GOVERNANCE_ALLOW_AUTH_DISABLED", "1")
    assert Settings(_env_file=None).auth_enabled is False


def test_auth_enabled_default_needs_no_flag(monkeypatch: pytest.MonkeyPatch) -> None:
    # The suite conftest runs with GOVERNANCE_AUTH_ENABLED=false + the allow
    # flag — clear both to see the shipped default.
    monkeypatch.delenv("GOVERNANCE_AUTH_ENABLED", raising=False)
    monkeypatch.delenv("GOVERNANCE_ALLOW_AUTH_DISABLED", raising=False)
    assert Settings(_env_file=None).auth_enabled is True
