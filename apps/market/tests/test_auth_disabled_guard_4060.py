"""#4060: ``auth_enabled=false`` requires ``MARKET_ALLOW_AUTH_DISABLED=1``.

Same two-flag guard as the wallet's ``WALLET_ALLOW_AUTH_DISABLED`` (#3305):
one stray env line must not drop the API-key barrier. The disable flag is the
plain ``AUTH_ENABLED`` — this Settings class carries no env prefix.
"""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from market_service.config import Settings


def test_auth_disabled_refused_without_allow_flag(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AUTH_ENABLED", "false")
    monkeypatch.delenv("MARKET_ALLOW_AUTH_DISABLED", raising=False)
    with pytest.raises(ValidationError, match="MARKET_ALLOW_AUTH_DISABLED"):
        Settings(_env_file=None)


def test_auth_disabled_allowed_with_allow_flag(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AUTH_ENABLED", "false")
    monkeypatch.setenv("MARKET_ALLOW_AUTH_DISABLED", "1")
    assert Settings(_env_file=None).auth_enabled is False


def test_auth_enabled_default_needs_no_flag() -> None:
    assert Settings(_env_file=None).auth_enabled is True
