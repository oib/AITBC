"""#4955 — ``require_market_api_key`` must answer 401, not 501, for a missing key.

Incident: on the test mesh ``MARKET_OPERATOR_API_KEY`` is unset, so a request
with no ``X-Api-Key`` at all fell through the user-tier authenticator's 401
into the operator-tier authenticator's 501 "API key not configured" — the
e2e suite's bare market client got 501 and ``test_market_escrow`` could never
pass. A caller that simply did not present a credential must get 401; 501 is
reserved for a genuinely unconfigured service (both tiers unset).
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import HTTPException

from market_service import main as market_main
from market_service.deps import require_market_api_key

USER_KEY = "user-tier-key"
OP_KEY = "operator-tier-key"


def _request(key: str | None = None) -> Any:
    headers = {"X-Api-Key": key} if key is not None else {}
    # APIKeyAuthenticator only reads ``.headers`` and checks
    # ``isinstance(connection, WebSocket)`` — a plain namespace is enough.
    return SimpleNamespace(headers=headers)


@pytest.fixture
def armed(monkeypatch):
    """Arm both tiers the way production runs it, then yield the two
    authenticator objects for per-test retuning."""
    user = market_main._market_user_key_auth
    op = market_main._market_operator_key_auth
    monkeypatch.setattr(user, "auth_enabled", True)
    monkeypatch.setattr(user, "expected_key", USER_KEY)
    monkeypatch.setattr(op, "auth_enabled", True)
    monkeypatch.setattr(op, "expected_key", OP_KEY)
    return user, op


async def test_missing_key_is_401_when_operator_key_unset(armed, monkeypatch):
    """Done-when core: user key armed, operator key unset, no header → 401
    (was 501 'API key not configured')."""
    _user, op = armed
    monkeypatch.setattr(op, "expected_key", None)
    with pytest.raises(HTTPException) as exc:
        await require_market_api_key(_request())
    assert exc.value.status_code == 401


async def test_wrong_key_is_401_when_operator_key_unset(armed, monkeypatch):
    _user, op = armed
    monkeypatch.setattr(op, "expected_key", None)
    with pytest.raises(HTTPException) as exc:
        await require_market_api_key(_request("not-the-key"))
    assert exc.value.status_code == 401


async def test_user_key_still_authenticates_when_operator_unset(armed, monkeypatch):
    _user, op = armed
    monkeypatch.setattr(op, "expected_key", None)
    result = await require_market_api_key(_request(USER_KEY))
    assert result["role"] == "market_admin"


async def test_both_keys_unset_still_501(armed, monkeypatch):
    """A genuinely unconfigured service keeps the 501 signal."""
    user, op = armed
    monkeypatch.setattr(user, "expected_key", None)
    monkeypatch.setattr(op, "expected_key", None)
    with pytest.raises(HTTPException) as exc:
        await require_market_api_key(_request())
    assert exc.value.status_code == 501


async def test_operator_tier_fallthrough_preserved(armed):
    """Both keys armed: a bad user key still reaches the operator tier —
    the operator credential authenticates and reports its own role."""
    result = await require_market_api_key(_request(OP_KEY))
    assert result["role"] == "market_operator"


async def test_no_key_with_both_armed_is_401(armed):
    with pytest.raises(HTTPException) as exc:
        await require_market_api_key(_request())
    assert exc.value.status_code == 401
