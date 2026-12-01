"""#3432 pins: the RBAC store is the single source of truth for roles.

Covers AUDIT-AC-AUTH-RBAC-STORE-VS-JWT-ROLE-1:
  (a) role assignments survive a restart (persisted store), so valid admin
      JWTs are not 403'd on permission-gated routes after a reboot;
  (b) a demotion takes effect immediately — a still-valid JWT carrying the
      old admin role no longer resolves admin on agent_auth or the
      middleware ``current_user`` path;
  (c) token refresh re-mints the *store* role, not the stale claim baked
      into the refresh token.
"""

from __future__ import annotations

import json

from fastapi.security import HTTPAuthorizationCredentials

from aitbc.auth.jwt import get_jwt_handler
from aitbc.auth.middleware import _user_from_bearer_credentials
from aitbc.auth.permissions import Permission, PermissionManager, Role, permission_manager
from agent_app.services.agent_auth import jwt_principal

_UID = "rbac3432_user"


def _access_token(user_id: str, role: str) -> str:
    result = get_jwt_handler().generate_token({"user_id": user_id, "username": user_id, "role": role, "permissions": []})
    return result["token"]


class TestStorePersistence:
    """(a) restart survival — a fresh PermissionManager rehydrates the file."""

    def test_role_assignment_survives_restart(self, tmp_path, monkeypatch):
        import aitbc.auth.permissions as perms_mod

        store = tmp_path / "rbac_roles.json"
        monkeypatch.setattr(perms_mod, "_STORE_PATH", store)

        first = PermissionManager()
        first.assign_role(_UID, Role.ADMIN)

        # Simulated restart: a brand-new manager must see the assignment.
        second = PermissionManager()
        assert second.get_user_role(_UID)["role"] == "admin"

    def test_custom_permission_grant_survives_restart(self, tmp_path, monkeypatch):
        import aitbc.auth.permissions as perms_mod

        store = tmp_path / "rbac_roles.json"
        monkeypatch.setattr(perms_mod, "_STORE_PATH", store)

        first = PermissionManager()
        first.assign_role(_UID, Role.USER)
        first.grant_custom_permission(_UID, Permission.AGENT_VIEW)

        second = PermissionManager()
        perms = second.get_user_permissions(_UID)
        assert perms["status"] == "success"
        assert Permission.AGENT_VIEW.value in perms["permissions"]

    def test_corrupt_store_file_starts_empty(self, tmp_path, monkeypatch):
        import aitbc.auth.permissions as perms_mod

        store = tmp_path / "rbac_roles.json"
        store.write_text("{not json", encoding="utf-8")
        monkeypatch.setattr(perms_mod, "_STORE_PATH", store)

        manager = PermissionManager()
        assert manager.get_user_role(_UID)["status"] == "error"

    def test_persisted_file_shape_is_stable(self, tmp_path, monkeypatch):
        import aitbc.auth.permissions as perms_mod

        store = tmp_path / "rbac_roles.json"
        monkeypatch.setattr(perms_mod, "_STORE_PATH", store)

        manager = PermissionManager()
        manager.assign_role(_UID, Role.OPERATOR)
        data = json.loads(store.read_text(encoding="utf-8"))
        assert data["user_roles"][_UID] == "operator"


class TestDemotionRevokesAdmin:
    """(b) store role wins over the JWT claim on every admin decision."""

    async def test_demoted_operator_loses_admin_on_jwt_principal(self):
        permission_manager.assign_role(_UID, Role.OPERATOR)
        token = _access_token(_UID, "operator")

        principal = await jwt_principal(token)
        assert principal is not None
        assert principal.is_admin is True

        # Demote while the JWT is still valid — the same token must stop
        # resolving admin immediately.
        permission_manager.assign_role(_UID, Role.USER)
        principal = await jwt_principal(token)
        assert principal is not None
        assert principal.is_admin is False

    async def test_promoted_user_gains_admin_on_jwt_principal(self):
        permission_manager.assign_role(_UID, Role.USER)
        token = _access_token(_UID, "user")

        principal = await jwt_principal(token)
        assert principal is not None
        assert principal.is_admin is False

        permission_manager.assign_role(_UID, Role.ADMIN)
        # Claim still says "user" — store promotion must win.
        principal = await jwt_principal(token)
        assert principal is not None
        assert principal.is_admin is True

    async def test_unknown_subject_keeps_token_claim(self):
        # Users the store does not know keep claim behavior — the reconcile
        # must not break tokens minted outside the RBAC flow.
        token = _access_token("rbac3432_never_assigned", "operator")
        principal = await jwt_principal(token)
        assert principal is not None
        assert principal.is_admin is True

    async def test_middleware_current_user_uses_store_role(self):
        permission_manager.assign_role(_UID, Role.ADMIN)
        token = _access_token(_UID, "admin")

        user = await _user_from_bearer_credentials(HTTPAuthorizationCredentials(scheme="Bearer", credentials=token))
        assert user is not None
        assert user["role"] == "admin"

        permission_manager.assign_role(_UID, Role.USER)
        user = await _user_from_bearer_credentials(HTTPAuthorizationCredentials(scheme="Bearer", credentials=token))
        assert user is not None
        assert user["role"] == "user"


class TestRefreshRemintsStoreRole:
    """(c) refresh consults the store instead of copying stale claims."""

    def test_refresh_after_demotion_mints_store_role(self):
        permission_manager.assign_role(_UID, Role.ADMIN)
        refresh = get_jwt_handler().generate_refresh_token({"user_id": _UID, "username": _UID, "role": "admin"})

        # Demote, then refresh with the still-valid refresh token.
        permission_manager.assign_role(_UID, Role.USER)
        result = get_jwt_handler().refresh_access_token(refresh["refresh_token"])
        assert result["status"] == "success"

        decoded = get_jwt_handler().decode_token_without_validation(result["token"])
        assert decoded["status"] == "success"
        assert decoded["payload"]["role"] == "user"

    def test_refresh_for_unknown_user_keeps_claim_role(self):
        refresh = get_jwt_handler().generate_refresh_token(
            {"user_id": "rbac3432_never_assigned", "username": "x", "role": "admin"}
        )
        result = get_jwt_handler().refresh_access_token(refresh["refresh_token"])
        assert result["status"] == "success"
        decoded = get_jwt_handler().decode_token_without_validation(result["token"])
        assert decoded["payload"]["role"] == "admin"
