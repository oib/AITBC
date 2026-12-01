"""Pins for #3434 — auth-layer docstrings must describe the credential
channels that actually work, and the dead ``_authenticate_websocket``
helper must not keep a shared-key acceptance path the live endpoints
closed under PI-API-004 (#1181).
"""

from __future__ import annotations

import inspect
import os
import re

from agent_app.routers.websocket import _authenticate_websocket

SRC = os.path.join(os.path.dirname(__file__), "..", "src", "agent_app")


def _read(rel: str) -> str:
    with open(os.path.join(SRC, rel)) as handle:
        return handle.read()


def test_authenticate_websocket_has_no_shared_key_path() -> None:
    """The dead helper must not keep accepting the shared operator key —
    ``?token=`` is JWT-only on the live endpoints (#1181)."""
    source = inspect.getsource(_authenticate_websocket)
    assert "shared_key_principal" not in source


def test_ws_token_channel_is_documented_as_jwt_only() -> None:
    """The ``?token=`` query param takes a JWT — not 'API key or JWT'."""
    source = _read(os.path.join("routers", "websocket.py"))
    assert "API key or JWT" not in source


def test_no_stale_advisory_logs_and_allows_docstrings() -> None:
    """Since #1846 a missing principal is 401 in advisory AND enforce —
    'advisory logs and allows' omits the anonymous rejection."""
    routers = os.path.join(SRC, "routers")
    offenders = []
    for name in os.listdir(routers):
        if not name.endswith(".py"):
            continue
        text = _read(os.path.join("routers", name))
        for match in re.finditer(r"``advisory`` logs and allows", text):
            offenders.append(f"{name}:{text[: match.start()].count(chr(10)) + 1}")
    assert offenders == []


def test_module_docstring_does_not_claim_byte_for_byte_pre_auth() -> None:
    source = _read(os.path.join("services", "agent_auth.py"))
    assert "byte-for-byte" not in source


def test_admin_auth_missing_is_not_a_real_log_event() -> None:
    """``admin_auth_missing`` was docstring fiction — no code emits it."""
    routers = os.path.join(SRC, "routers")
    offenders = []
    for name in os.listdir(routers):
        if name.endswith(".py") and "admin_auth_missing" in _read(os.path.join("routers", name)):
            offenders.append(name)
    assert offenders == []


def test_ws_principal_still_rejects_shared_key_shaped_token() -> None:
    """Guard (passes fixed and unfixed): the live resolver never took the
    shared key via ``?token=`` — only the dead helper did."""
    import asyncio

    from agent_app.services.agent_auth import resolve_ws_principal

    async def _check() -> None:
        assert await resolve_ws_principal("not-a-jwt") is None
        assert await resolve_ws_principal(None) is None

    asyncio.run(_check())
