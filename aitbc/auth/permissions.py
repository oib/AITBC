"""
Permissions and Role-Based Access Control for AITBC services.

Extracted from ``apps/agent-coordinator/src/app/auth/permissions.py``.
Provides a comprehensive RBAC system with roles, permissions, and
custom permission grants.
"""

from __future__ import annotations

import json
import os
import threading
from dataclasses import dataclass
from enum import Enum
from typing import Any

from aitbc.aitbc_logging import get_logger
from aitbc.constants import DATA_DIR

logger = get_logger(__name__)

# #3432: the RBAC store is the source of truth for roles — it must survive
# restarts or every boot 403s valid admin JWTs on permission-gated routes.
# Lives next to the agent DB so it inherits the same AITBC_DATA_DIR override.
_STORE_PATH = DATA_DIR / "data" / "rbac_roles.json"

# Expected failure surface for the dict-style PermissionManager APIs below:
# the methods only touch in-memory dict/set stores, so the raisable set is
# data-shape builtins (bad role/permission argument types, unhashable keys).
# Anything outside propagates rather than silently reporting an RBAC error.
_RBAC_ERRORS = (
    AttributeError,
    KeyError,
    TypeError,
    ValueError,
)


class Permission(Enum):
    """System permissions enumeration."""

    AGENT_REGISTER = "agent:register"
    AGENT_UNREGISTER = "agent:unregister"
    AGENT_UPDATE_STATUS = "agent:update_status"
    AGENT_VIEW = "agent:view"
    AGENT_DISCOVER = "agent:discover"
    TASK_SUBMIT = "task:submit"
    TASK_VIEW = "task:view"
    TASK_UPDATE = "task:update"
    TASK_CANCEL = "task:cancel"
    TASK_ASSIGN = "task:assign"
    LOAD_BALANCER_VIEW = "load_balancer:view"
    LOAD_BALANCER_UPDATE = "load_balancer:update"
    LOAD_BALANCER_STRATEGY = "load_balancer:strategy"
    REGISTRY_VIEW = "registry:view"
    REGISTRY_UPDATE = "registry:update"
    REGISTRY_STATS = "registry:stats"
    MESSAGE_SEND = "message:send"
    MESSAGE_BROADCAST = "message:broadcast"
    MESSAGE_VIEW = "message:view"
    AI_LEARNING_EXPERIENCE = "ai:learning:experience"
    AI_LEARNING_STATS = "ai:learning:stats"
    AI_LEARNING_PREDICT = "ai:learning:predict"
    AI_LEARNING_RECOMMEND = "ai:learning:recommend"
    AI_NEURAL_CREATE = "ai:neural:create"
    AI_NEURAL_TRAIN = "ai:neural:train"
    AI_NEURAL_PREDICT = "ai:neural:predict"
    AI_MODEL_CREATE = "ai:model:create"
    AI_MODEL_TRAIN = "ai:model:train"
    AI_MODEL_PREDICT = "ai:model:predict"
    CONSENSUS_NODE_REGISTER = "consensus:node:register"
    CONSENSUS_PROPOSAL_CREATE = "consensus:proposal:create"
    CONSENSUS_PROPOSAL_VOTE = "consensus:proposal:vote"
    CONSENSUS_ALGORITHM = "consensus:algorithm"
    CONSENSUS_STATS = "consensus:stats"
    SYSTEM_HEALTH = "system:health"
    SYSTEM_STATS = "system:stats"
    SYSTEM_CONFIG = "system:config"
    SYSTEM_LOGS = "system:logs"
    USER_CREATE = "user:create"
    USER_UPDATE = "user:update"
    USER_DELETE = "user:delete"
    USER_VIEW = "user:view"
    USER_MANAGE_ROLES = "user:manage_roles"
    SECURITY_VIEW = "security:view"
    SECURITY_MANAGE = "security:manage"
    SECURITY_AUDIT = "security:audit"


class Role(Enum):
    """System roles enumeration."""

    ADMIN = "admin"
    OPERATOR = "operator"
    USER = "user"
    READONLY = "readonly"
    AGENT = "agent"
    API_USER = "api_user"


@dataclass
class RolePermission:
    """Role to permission mapping."""

    role: Role
    permissions: set[Permission]
    description: str


class PermissionManager:
    """Permission and role management system."""

    def __init__(self) -> None:
        self.role_permissions = self._initialize_role_permissions()
        self.user_roles: dict[str, Role] = {}
        self.user_permissions: dict[str, set[Permission]] = {}
        self.custom_permissions: dict[str, set[Permission]] = {}
        # Serializes read-modify-write + persist so a concurrent
        # assign/grant cannot interleave a torn store write.
        self._persist_lock = threading.Lock()
        self._load_persisted()

    def _load_persisted(self) -> None:
        """Rehydrate user roles and custom grants from ``_STORE_PATH``.

        A missing or corrupt file starts empty (same degrade as the public
        key registry); unknown role/permission values from a newer writer
        are skipped with a warning rather than killing startup.
        """
        try:
            raw = _STORE_PATH.read_text(encoding="utf-8")
        except OSError:
            return
        try:
            data = json.loads(raw)
        except ValueError:
            logger.error("RBAC store %s is not valid JSON; starting with no roles", _STORE_PATH)
            return
        for user_id, role_value in (data.get("user_roles") or {}).items():
            try:
                role = Role(role_value)
            except ValueError:
                logger.warning("RBAC store: skipping unknown role %r for %s", role_value, user_id)
                continue
            self.user_roles[user_id] = role
            self.user_permissions[user_id] = self.role_permissions.get(role, set())
        for user_id, perm_values in (data.get("custom_permissions") or {}).items():
            perms: set[Permission] = set()
            for value in perm_values or ():
                try:
                    perms.add(Permission(value))
                except ValueError:
                    logger.warning("RBAC store: skipping unknown permission %r for %s", value, user_id)
            if perms:
                self.custom_permissions[user_id] = perms
        if self.user_roles or self.custom_permissions:
            logger.info(
                "RBAC store: rehydrated %d role(s), %d custom grant(s)", len(self.user_roles), len(self.custom_permissions)
            )

    def _persist_locked(self) -> None:
        """Write the mutable RBAC maps to ``_STORE_PATH`` (caller holds the lock)."""
        payload = {
            "user_roles": {uid: role.value for uid, role in self.user_roles.items()},
            "custom_permissions": {uid: sorted(p.value for p in perms) for uid, perms in self.custom_permissions.items()},
        }
        try:
            _STORE_PATH.parent.mkdir(parents=True, exist_ok=True)
            tmp = _STORE_PATH.with_suffix(".tmp")
            tmp.write_text(json.dumps(payload, indent=2, sort_keys=True), encoding="utf-8")
            os.replace(tmp, _STORE_PATH)
        except OSError as e:
            # Degrade in-memory rather than fail the role change; the gap is
            # loud in the logs and heals on the next successful write.
            logger.error("RBAC store persist failed for %s: %s", _STORE_PATH, e)

    def _initialize_role_permissions(self) -> dict[Role, set[Permission]]:
        """Initialize default role permissions."""
        return {
            Role.ADMIN: set(Permission),  # All permissions
            Role.OPERATOR: {
                Permission.AGENT_REGISTER,
                Permission.AGENT_UNREGISTER,
                Permission.AGENT_UPDATE_STATUS,
                Permission.AGENT_VIEW,
                Permission.AGENT_DISCOVER,
                Permission.TASK_SUBMIT,
                Permission.TASK_VIEW,
                Permission.TASK_UPDATE,
                Permission.TASK_CANCEL,
                Permission.TASK_ASSIGN,
                Permission.LOAD_BALANCER_VIEW,
                Permission.LOAD_BALANCER_UPDATE,
                Permission.LOAD_BALANCER_STRATEGY,
                Permission.REGISTRY_VIEW,
                Permission.REGISTRY_UPDATE,
                Permission.REGISTRY_STATS,
                Permission.MESSAGE_SEND,
                Permission.MESSAGE_BROADCAST,
                Permission.MESSAGE_VIEW,
                Permission.AI_LEARNING_EXPERIENCE,
                Permission.AI_LEARNING_STATS,
                Permission.AI_LEARNING_PREDICT,
                Permission.AI_LEARNING_RECOMMEND,
                Permission.AI_NEURAL_CREATE,
                Permission.AI_NEURAL_TRAIN,
                Permission.AI_NEURAL_PREDICT,
                Permission.AI_MODEL_CREATE,
                Permission.AI_MODEL_TRAIN,
                Permission.AI_MODEL_PREDICT,
                Permission.CONSENSUS_NODE_REGISTER,
                Permission.CONSENSUS_PROPOSAL_CREATE,
                Permission.CONSENSUS_PROPOSAL_VOTE,
                Permission.CONSENSUS_ALGORITHM,
                Permission.CONSENSUS_STATS,
                Permission.SYSTEM_HEALTH,
                Permission.SYSTEM_STATS,
            },
            Role.USER: {
                Permission.AGENT_VIEW,
                Permission.AGENT_DISCOVER,
                Permission.TASK_VIEW,
                Permission.LOAD_BALANCER_VIEW,
                Permission.REGISTRY_VIEW,
                Permission.REGISTRY_STATS,
                Permission.MESSAGE_VIEW,
                Permission.AI_LEARNING_STATS,
                Permission.AI_LEARNING_PREDICT,
                Permission.AI_LEARNING_RECOMMEND,
                Permission.AI_NEURAL_PREDICT,
                Permission.AI_MODEL_PREDICT,
                Permission.CONSENSUS_STATS,
                Permission.SYSTEM_HEALTH,
            },
            Role.READONLY: {
                Permission.AGENT_VIEW,
                Permission.LOAD_BALANCER_VIEW,
                Permission.REGISTRY_VIEW,
                Permission.REGISTRY_STATS,
                Permission.MESSAGE_VIEW,
                Permission.AI_LEARNING_STATS,
                Permission.CONSENSUS_STATS,
                Permission.SYSTEM_HEALTH,
            },
            Role.AGENT: {
                Permission.AGENT_UPDATE_STATUS,
                Permission.TASK_VIEW,
                Permission.TASK_UPDATE,
                Permission.MESSAGE_SEND,
                Permission.MESSAGE_VIEW,
                Permission.AI_LEARNING_EXPERIENCE,
                Permission.SYSTEM_HEALTH,
            },
            Role.API_USER: {
                Permission.AGENT_VIEW,
                Permission.AGENT_DISCOVER,
                Permission.TASK_SUBMIT,
                Permission.TASK_VIEW,
                Permission.LOAD_BALANCER_VIEW,
                Permission.REGISTRY_STATS,
                Permission.AI_LEARNING_STATS,
                Permission.AI_LEARNING_PREDICT,
                Permission.SYSTEM_HEALTH,
            },
        }

    def assign_role(self, user_id: str, role: Role) -> dict[str, Any]:
        """Assign role to user."""
        try:
            with self._persist_lock:
                self.user_roles[user_id] = role
                self.user_permissions[user_id] = self.role_permissions.get(role, set())
                self._persist_locked()
            return {
                "status": "success",
                "user_id": user_id,
                "role": role.value,
                "permissions": [perm.value for perm in self.user_permissions[user_id]],
            }
        except _RBAC_ERRORS as e:
            logger.error("Error assigning role: %s", e)
            return {"status": "error", "message": str(e)}

    def get_user_role(self, user_id: str) -> dict[str, Any]:
        """Get user's role."""
        try:
            role = self.user_roles.get(user_id)
            if not role:
                return {"status": "error", "message": "User role not found"}
            return {"status": "success", "user_id": user_id, "role": role.value}
        except _RBAC_ERRORS as e:
            logger.error("Error getting user role: %s", e)
            return {"status": "error", "message": str(e)}

    def get_user_permissions(self, user_id: str) -> dict[str, Any]:
        """Get user's permissions."""
        try:
            role_perms = self.user_permissions.get(user_id, set())
            custom_perms = self.custom_permissions.get(user_id, set())
            all_permissions = role_perms.union(custom_perms)
            return {
                "status": "success",
                "user_id": user_id,
                "permissions": [perm.value for perm in all_permissions],
                "role_permissions": len(role_perms),
                "custom_permissions": len(custom_perms),
                "total_permissions": len(all_permissions),
            }
        except _RBAC_ERRORS as e:
            logger.error("Error getting user permissions: %s", e)
            return {"status": "error", "message": str(e)}

    def has_permission(self, user_id: str, permission: Permission) -> bool:
        """Check if user has specific permission."""
        try:
            user_perms = self.user_permissions.get(user_id, set())
            custom_perms = self.custom_permissions.get(user_id, set())
            return permission in user_perms or permission in custom_perms
        except _RBAC_ERRORS as e:
            logger.error("Error checking permission: %s", e)
            return False

    def has_permissions(self, user_id: str, permissions: list[Permission]) -> dict[str, Any]:
        """Check if user has all specified permissions."""
        try:
            results = {}
            for perm in permissions:
                results[perm.value] = self.has_permission(user_id, perm)
            all_granted = all(results.values())
            return {
                "status": "success",
                "user_id": user_id,
                "all_permissions_granted": all_granted,
                "permission_results": results,
            }
        except _RBAC_ERRORS as e:
            logger.error("Error checking permissions: %s", e)
            return {"status": "error", "message": str(e)}

    def grant_custom_permission(self, user_id: str, permission: Permission) -> dict[str, Any]:
        """Grant custom permission to user."""
        try:
            with self._persist_lock:
                if user_id not in self.custom_permissions:
                    self.custom_permissions[user_id] = set()
                self.custom_permissions[user_id].add(permission)
                self._persist_locked()
            return {
                "status": "success",
                "user_id": user_id,
                "permission": permission.value,
                "total_custom_permissions": len(self.custom_permissions[user_id]),
            }
        except _RBAC_ERRORS as e:
            logger.error("Error granting custom permission: %s", e)
            return {"status": "error", "message": str(e)}

    def revoke_custom_permission(self, user_id: str, permission: Permission) -> dict[str, Any]:
        """Revoke custom permission from user."""
        try:
            if user_id in self.custom_permissions:
                with self._persist_lock:
                    self.custom_permissions[user_id].discard(permission)
                    self._persist_locked()
                return {
                    "status": "success",
                    "user_id": user_id,
                    "permission": permission.value,
                    "remaining_custom_permissions": len(self.custom_permissions[user_id]),
                }
            else:
                return {"status": "error", "message": "No custom permissions found for user"}
        except _RBAC_ERRORS as e:
            logger.error("Error revoking custom permission: %s", e)
            return {"status": "error", "message": str(e)}

    def get_role_permissions(self, role: Role) -> dict[str, Any]:
        """Get all permissions for a role."""
        try:
            permissions = self.role_permissions.get(role, set())
            return {
                "status": "success",
                "role": role.value,
                "permissions": [perm.value for perm in permissions],
                "total_permissions": len(permissions),
            }
        except _RBAC_ERRORS as e:
            logger.error("Error getting role permissions: %s", e)
            return {"status": "error", "message": str(e)}

    def list_all_roles(self) -> dict[str, Any]:
        """List all available roles and their permissions."""
        try:
            roles_data = {}
            for role, permissions in self.role_permissions.items():
                roles_data[role.value] = {
                    "description": self._get_role_description(role),
                    "permissions": [perm.value for perm in permissions],
                    "total_permissions": len(permissions),
                }
            return {"status": "success", "total_roles": len(roles_data), "roles": roles_data}
        except _RBAC_ERRORS as e:
            logger.error("Error listing roles: %s", e)
            return {"status": "error", "message": str(e)}

    def _get_role_description(self, role: Role) -> str:
        """Get description for role."""
        descriptions = {
            Role.ADMIN: "Full system access including user management",
            Role.OPERATOR: "Operational access without user management",
            Role.USER: "Basic user access for viewing and basic operations",
            Role.READONLY: "Read-only access to system information",
            Role.AGENT: "Agent-specific access for automated operations",
            Role.API_USER: "Limited API access for external integrations",
        }
        return descriptions.get(role, "No description available")

    def get_permission_stats(self) -> dict[str, Any]:
        """Get statistics about permissions and users."""
        try:
            stats: dict[str, Any] = {
                "total_permissions": len(Permission),
                "total_roles": len(Role),
                "total_users": len(self.user_roles),
                "users_by_role": {},
                "custom_permission_users": len(self.custom_permissions),
            }
            for _user_id, role in self.user_roles.items():
                role_name = role.value
                stats["users_by_role"][role_name] = stats["users_by_role"].get(role_name, 0) + 1
            return {"status": "success", "stats": stats}
        except _RBAC_ERRORS as e:
            logger.error("Error getting permission stats: %s", e)
            return {"status": "error", "message": str(e)}


# Global instance (agent-coordinator compatibility)
permission_manager = PermissionManager()


def principal_has_permission(user: dict[str, Any], permission: Permission) -> bool:
    """Effective permission check honoring a presented API key's scope.

    JWT/session principals keep the role-store check. API-key principals
    (``auth_type == "api_key"``) must additionally list the permission in the
    key's declared ``permissions`` scope — the grant is the intersection of
    the bound user's role-store permissions and the key scope (#1856). Keys
    with an empty scope therefore reach no permission-gated route.
    """
    user_id = user.get("user_id") or user.get("sub") or ""
    if not permission_manager.has_permission(str(user_id), permission):
        return False
    if user.get("auth_type") == "api_key":
        return permission.value in (user.get("permissions") or [])
    return True


__all__ = [
    "Permission",
    "PermissionManager",
    "Role",
    "RolePermission",
    "permission_manager",
    "principal_has_permission",
]
