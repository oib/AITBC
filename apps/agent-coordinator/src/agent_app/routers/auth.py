from typing import Annotated, Any

from fastapi import APIRouter, Body, Depends, Header, HTTPException, Request

from aitbc.aitbc_logging import get_logger
from aitbc.auth import (
    api_key_manager,
    get_jwt_handler,
    get_current_user,
    Permission,
    Role,
    permission_manager,
    principal_has_permission,
)
from aitbc.rate_limiting import rate_limit

jwt_handler = get_jwt_handler()

logger = get_logger(__name__)
router = APIRouter(prefix="/api/v1/auth", tags=["authentication"])


def _resolve_demo_credentials(username: str, password: str) -> tuple[str, Role]:
    """Map demo username/password env credentials to (user_id, role)."""
    import os

    # Get passwords from environment (no hardcoded defaults)
    admin_password = os.getenv("ADMIN_PASSWORD")
    operator_password = os.getenv("OPERATOR_PASSWORD")
    user_password = os.getenv("USER_PASSWORD")

    if not admin_password:
        raise HTTPException(status_code=500, detail="ADMIN_PASSWORD environment variable not configured")
    if not operator_password:
        raise HTTPException(status_code=500, detail="OPERATOR_PASSWORD environment variable not configured")
    if not user_password:
        raise HTTPException(status_code=500, detail="USER_PASSWORD environment variable not configured")

    demo_users = {
        "admin": admin_password,
        "operator": operator_password,
        "user": user_password,
    }

    # Validate credentials (timing-safe password comparison; #3428: bytes
    # compare so a non-ASCII password can never raise TypeError -> 500)
    from ..services.agent_auth import const_time_text_eq

    if username == "admin" and const_time_text_eq(password, demo_users["admin"]):
        return "admin_001", Role.ADMIN
    if username == "operator" and const_time_text_eq(password, demo_users["operator"]):
        return "operator_001", Role.OPERATOR
    if username == "user" and const_time_text_eq(password, demo_users["user"]):
        return "user_001", Role.USER
    raise HTTPException(status_code=401, detail="Invalid credentials")


@router.post("/login")
@rate_limit(rate=50, per=60)
def login(request: Request, login_data: dict[str, str]) -> dict[str, Any]:
    """User login with username and password"""
    try:
        username = login_data.get("username")
        password = login_data.get("password")

        # Validate input
        if not username or not password:
            raise HTTPException(status_code=422, detail="Username and password are required")

        # Reject empty strings
        if username == "" or password == "":  # nosec
            raise HTTPException(status_code=422, detail="Username and password cannot be empty")

        user_id, role = _resolve_demo_credentials(username, password)

        permission_manager.assign_role(user_id, role)
        token_result = jwt_handler.generate_token(
            {
                "user_id": user_id,
                "username": username,
                "role": role.value,
                "permissions": [perm.value for perm in permission_manager.user_permissions.get(user_id, set())],
            }
        )
        refresh_result = jwt_handler.generate_refresh_token({"user_id": user_id, "username": username, "role": role.value})
        return {
            "status": "success",
            "user_id": user_id,
            "username": username,
            "role": role.value,
            "access_token": token_result["token"],
            "refresh_token": refresh_result["refresh_token"],
            "expires_at": token_result["expires_at"],
            "token_type": token_result["token_type"],
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.error("Error during login: %s", e)
        logger.exception("Unhandled exception")

        raise HTTPException(status_code=500, detail="Internal server error") from e


@router.post("/refresh")
@rate_limit(rate=100, per=60)
def refresh_token(request: Request, refresh_data: dict[str, str]) -> dict[str, Any]:
    """Refresh access token using refresh token"""
    try:
        refresh_token = refresh_data.get("refresh_token")
        if not refresh_token:
            raise HTTPException(status_code=422, detail="Refresh token is required")
        result = jwt_handler.refresh_access_token(refresh_token)
        if result["status"] == "error":
            raise HTTPException(status_code=401, detail=result["message"])
        return result
    except HTTPException:
        raise
    except Exception as e:
        logger.error("Error refreshing token: %s", e)
        logger.exception("Unhandled exception")

        raise HTTPException(status_code=500, detail="Internal server error") from e


@router.post("/validate")
@rate_limit(rate=200, per=60)
def validate_token(request: Request, validate_data: dict[str, str]) -> dict[str, Any]:
    """Validate JWT token"""
    try:
        token = validate_data.get("token")
        if not token:
            raise HTTPException(status_code=422, detail="Token is required")
        result = jwt_handler.validate_token(token)
        if not result["valid"]:
            raise HTTPException(status_code=401, detail=result["message"])
        return result
    except HTTPException:
        raise
    except Exception as e:
        logger.error("Error validating token: %s", e)
        logger.exception("Unhandled exception")

        raise HTTPException(status_code=500, detail="Internal server error") from e


@router.post("/api-key/generate")
@rate_limit(rate=50, per=60)
def generate_api_key(
    request: Request,
    user_id: str,
    permissions: list[str] | None,
    current_user: Annotated[dict[str, Any], Depends(get_current_user)],
) -> dict[str, Any]:
    """Generate API key for user"""
    try:
        if not principal_has_permission(current_user, Permission.SECURITY_MANAGE):
            raise HTTPException(status_code=403, detail="Insufficient permissions")
        result = api_key_manager.generate_api_key(user_id, permissions or [])
        return result
    except HTTPException:
        raise
    except Exception as e:
        logger.error("Error generating API key: %s", e)
        logger.exception("Unhandled exception")

        raise HTTPException(status_code=500, detail="Internal server error") from e


@router.post("/api-key/validate")
@rate_limit(rate=200, per=60)
def validate_api_key(request: Request, api_key: Annotated[str, Body(embed=True)]) -> dict[str, Any]:
    """Validate API key.

    The key travels in the JSON body (``{"api_key": "..."}``), never in the
    URL — a query parameter lands in nginx access logs in plaintext.
    """
    try:
        result = api_key_manager.validate_api_key(api_key)
        if not result["valid"]:
            raise HTTPException(status_code=401, detail="Invalid API key")
        return result
    except HTTPException:
        raise
    except Exception as e:
        logger.error("Error validating API key: %s", e)
        logger.exception("Unhandled exception")

        raise HTTPException(status_code=500, detail="Internal server error") from e


@router.delete("/api-key")
@rate_limit(rate=50, per=60)
def revoke_api_key(
    request: Request,
    x_api_key: Annotated[str, Header()],
    current_user: Annotated[dict[str, Any], Depends(get_current_user)],
) -> dict[str, Any]:
    """Revoke API key.

    The key travels in the ``X-API-Key`` header, never in the URL — a path
    segment lands in nginx access logs in plaintext.
    """
    api_key = x_api_key
    try:
        if not principal_has_permission(current_user, Permission.SECURITY_MANAGE):
            raise HTTPException(status_code=403, detail="Insufficient permissions")
        result = api_key_manager.revoke_api_key(api_key)
        return result
    except HTTPException:
        raise
    except Exception as e:
        logger.error("Error revoking API key: %s", e)
        logger.exception("Unhandled exception")

        raise HTTPException(status_code=500, detail="Internal server error") from e
