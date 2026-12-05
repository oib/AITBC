"""
Common error handling utilities for AITBC CLI
Provides standardized error handling patterns and utilities for CLI commands
"""

import json as _json
import sys
from collections.abc import Callable
from functools import wraps
from typing import Any

import click

from . import error, warning

# ---------------------------------------------------------------------------
# Error hierarchy
# ---------------------------------------------------------------------------


class CLIError(Exception):
    """Base exception for CLI errors.

    ``message`` is the raw user-facing message (no prefix).
    ``exit_code`` is the process exit code to use.
    """

    def __init__(self, message: str, exit_code: int = 1):
        self.message = message
        self.exit_code = exit_code
        super().__init__(self.message)


class NetworkError(CLIError):
    """Network-related errors (exit 2)"""

    def __init__(self, message: str):
        super().__init__(message, exit_code=2)
        self.message = f"Network error: {message}"


class NotFoundError(CLIError):
    """Requested resource does not exist (exit 2 — same code bridge
    ``status``/``proof`` report for a missing transfer, #2445)."""

    def __init__(self, message: str):
        super().__init__(message, exit_code=2)


class ConfigurationError(CLIError):
    """Configuration-related errors (exit 3)"""

    def __init__(self, message: str):
        super().__init__(message, exit_code=3)
        self.message = f"Configuration error: {message}"


class ValidationError(CLIError):
    """Validation errors for user input (exit 4)"""

    def __init__(self, message: str):
        super().__init__(message, exit_code=4)
        self.message = f"Validation error: {message}"


class APIError(CLIError):
    """API-related errors (exit 5)"""

    def __init__(self, message: str, status_code: int | None = None):
        msg = f"API error: {message}"
        if status_code:
            msg += f" (HTTP {status_code})"
        super().__init__(msg, exit_code=5)
        self.message = msg


# ---------------------------------------------------------------------------
# Auto-categorisation
# ---------------------------------------------------------------------------

_NETWORK_KEYWORDS = ("network", "connect", "connection", "timeout", "unreachable", "refused", "node at", "rpc")
_CONFIG_KEYWORDS = ("config", "configuration", "settings file", "missing config")
_VALIDATION_KEYWORDS = ("valid", "missing", "required", "invalid", "must be", "no such", "not found")
_API_KEYWORDS = ("api", "http", "response", "status code", "endpoint returned", "request failed")


def _categorize_from_exception(from_exception: Exception) -> type[CLIError] | None:
    """Return the CLIError subclass matching the exception type, if any."""
    exc_name = type(from_exception).__name__
    if exc_name == "NetworkError" or "Connection" in exc_name or "Timeout" in exc_name:
        return NetworkError
    if "Config" in exc_name or "Settings" in exc_name:
        return ConfigurationError
    if "Validation" in exc_name or "ValueError" in exc_name:
        return ValidationError
    return None


_NOT_FOUND_KEYWORDS = ("not found", "no such", "does not exist")


def _has_keyword(msg_lower: str, keywords: tuple[str, ...]) -> bool:
    return any(kw in msg_lower for kw in keywords)


def _categorize_by_keywords(msg_lower: str) -> type[CLIError]:
    """Return the CLIError subclass whose keywords appear in the message."""
    # Order matters: network/config first so "host not found" stays a
    # NetworkError; not-found before validation so missing resources exit 2
    # everywhere instead of splitting between 2 and 4 (#2438).
    if _has_keyword(msg_lower, _NETWORK_KEYWORDS):
        return NetworkError
    if _has_keyword(msg_lower, _CONFIG_KEYWORDS):
        return ConfigurationError
    if _has_keyword(msg_lower, _NOT_FOUND_KEYWORDS):
        return NotFoundError
    if _has_keyword(msg_lower, _VALIDATION_KEYWORDS):
        return ValidationError
    if _has_keyword(msg_lower, _API_KEYWORDS):
        return APIError
    return CLIError


def _categorize(message: str, from_exception: Exception | None) -> type[CLIError]:
    """Pick the right CLIError subclass based on message keywords / exception type."""
    # Check exception type first
    if from_exception is not None:
        from_type = _categorize_from_exception(from_exception)
        if from_type is not None:
            return from_type

    # Keyword matching on message
    return _categorize_by_keywords(message.lower())


# Canonical "log in first" message — printed when a command needs a
# credential and the store has none for this environment (CLI-AUTHHINT-1).
LOGIN_HINT = "No login for this environment. Run: aitbc auth login --wallet <name>"

# Printed on a 401 when a credential IS configured — the server rejected
# it, so the fix is a refresh, not a first login (#2095).
LOGIN_REJECTED_HINT = "Stored credential rejected by the server (401). Run: aitbc auth login --wallet <name> to refresh it"


def is_unauthorized(exc: BaseException | None) -> bool:
    """True when the exception's underlying HTTP response was a 401.

    ``AITBCHTTPClient`` wraps ``requests.HTTPError``; the status lives on
    ``__cause__.response.status_code``.
    """
    response = getattr(getattr(exc, "__cause__", None), "response", None)
    return getattr(response, "status_code", None) == 401


# ---------------------------------------------------------------------------
# abort() — the canonical way to signal an error from a command
# ---------------------------------------------------------------------------


def _resolve_error_format(ctx: click.Context | None) -> str:
    """Command-level ``--format``/``--output`` wins, then ``ctx.obj``."""
    fmt = "table"
    if ctx is not None:
        if ctx.obj:
            fmt = ctx.obj.get("output_format", "table")
        params = getattr(ctx, "params", None)
        if isinstance(params, dict):
            leaf = params.get("output_format") or params.get("format")
            if leaf:
                fmt = leaf
    return fmt


def _json_error_payload(
    exc: CLIError,
    message: str,
    from_exception: Exception | None,
    extra: dict[str, Any] | None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "error": type(exc).__name__,
        "message": message,
        "exit_code": exc.exit_code,
    }
    if from_exception is not None:
        payload["cause"] = type(from_exception).__name__
        payload["detail"] = str(from_exception)
    if extra:
        payload.update(extra)
    return payload


def abort(
    ctx: click.Context | None,
    message: str,
    *,
    error_type: type[CLIError] | None = None,
    from_exception: Exception | None = None,
    extra: dict[str, Any] | None = None,
) -> None:
    """Print an error (respecting ``--output`` format) and raise a ``CLIError``.

    The raised ``CLIError`` is caught by ``main()`` which exits with the
    appropriate code — no traceback is shown.

    Args:
        ctx: Click context (used to read ``output_format``). ``None`` is safe.
        message: Human-facing error message.
        error_type: Specific ``CLIError`` subclass. If ``None``, auto-categorised.
        from_exception: Original exception (preserves cause chain, adds detail to JSON).
        extra: Additional fields merged into the JSON error payload (#2456 —
            e.g. ``locked_until`` parsed out of a policy refusal).

    Raises:
        CLIError: (or a subclass) — always.
    """
    # #2438: most call sites pass ctx=None; without this the JSON branch is
    # unreachable and refusals print plain stderr even under --output json.
    # The active click context still knows the requested format.
    if ctx is None:
        ctx = click.get_current_context(silent=True)
    if error_type is None:
        error_type = _categorize(message, from_exception)

    exc = error_type(message)
    if from_exception is not None:
        exc.__cause__ = from_exception

    fmt = _resolve_error_format(ctx)

    if fmt in ("json", "yaml"):
        click.echo(_json.dumps(_json_error_payload(exc, message, from_exception, extra), indent=2))
    else:
        error(message)

    raise exc from from_exception


# ---------------------------------------------------------------------------
# Decorators (kept for backward compatibility)
# ---------------------------------------------------------------------------


def handle_cli_error(func: Callable) -> Callable:
    """
    Decorator to standardize error handling in CLI commands.

    Catches common exceptions and displays user-friendly error messages.

    Args:
        func: Function to wrap with error handling

    Returns:
        Wrapped function with standardized error handling
    """

    @wraps(func)
    def wrapper(*args, **kwargs):
        try:
            return func(*args, **kwargs)
        except CLIError as e:
            error(e.message)
            sys.exit(e.exit_code)
        except KeyboardInterrupt:
            warning("\nOperation cancelled by user")
            sys.exit(130)
        # decorator boundary: any failure becomes exit 1
        except Exception as e:  # noqa: BLE001
            error(f"Unexpected error: {e}")
            sys.exit(1)

    return wrapper


def handle_async_cli_error(func: Callable) -> Callable:
    """
    Decorator to standardize error handling in async CLI commands.

    Args:
        func: Async function to wrap with error handling

    Returns:
        Wrapped async function with standardized error handling
    """

    @wraps(func)
    async def wrapper(*args, **kwargs):
        try:
            return await func(*args, **kwargs)
        except CLIError as e:
            error(e.message)
            sys.exit(e.exit_code)
        except KeyboardInterrupt:
            warning("\nOperation cancelled by user")
            sys.exit(130)
        # decorator boundary: any failure becomes exit 1
        except Exception as e:  # noqa: BLE001
            error(f"Unexpected error: {e}")
            sys.exit(1)

    return wrapper


def safe_execute(
    operation: Callable, error_message: str = "Operation failed", default_return: Any = None, raise_on_error: bool = False
) -> Any:
    """
    Safely execute an operation with standardized error handling.

    Args:
        operation: Function to execute
        error_message: Custom error message prefix
        default_return: Value to return on error (if not raising)
        raise_on_error: Whether to raise exception on error

    Returns:
        Operation result or default_return on error

    Raises:
        Exception: If raise_on_error is True and operation fails
    """
    try:
        return operation()
    # generic helper boundary; raise_on_error re-raises unchanged
    except Exception as e:  # noqa: BLE001
        if raise_on_error:
            raise
        error(f"{error_message}: {e}")
        return default_return


def validate_required_fields(data: dict, required_fields: list) -> None:
    """
    Validate that required fields are present in data dictionary.

    Args:
        data: Dictionary to validate
        required_fields: List of required field names

    Raises:
        ValidationError: If any required field is missing
    """
    missing_fields = [field for field in required_fields if field not in data or data[field] is None]
    if missing_fields:
        raise ValidationError(f"Missing required fields: {', '.join(missing_fields)}")


def validate_url(url: str) -> bool:
    """
    Validate URL format.

    Args:
        url: URL string to validate

    Returns:
        True if valid, False otherwise
    """
    import re

    url_pattern = re.compile(
        r"^https?://"  # http:// or https://
        r"(?:(?:[A-Z0-9](?:[A-Z0-9-]{0,61}[A-Z0-9])?\.)+(?:[A-Z]{2,6}\.?|[A-Z0-9-]{2,}\.?)|"  # domain...
        r"localhost|"  # localhost...
        r"\d{1,3}\.\d{1,3}\.\d{1,3}\.\d{1,3})"  # ...or ip
        r"(?::\d+)?"  # optional port
        r"(?:/?|[/?]\S+)$",
        re.IGNORECASE,
    )
    return bool(url_pattern.match(url))


def validate_address(address: str) -> bool:
    """
    Validate AITBC/Ethereum address format.

    Matches an 0x-prefixed hex address (20 bytes). Legacy ``ait1/aitbc1``
    addresses are no longer accepted. Checksummed validation is handled by the
    stricter :func:`aitbc.utils.validation.validate_address` when needed.

    Args:
        address: Address string

    Returns:
        True if valid, False otherwise
    """
    if not address:
        return False
    if not (address.startswith("0x") and len(address) == 42):
        return False
    try:
        from eth_utils import is_address

        return bool(is_address(address))
    except (ImportError, TypeError, ValueError, AttributeError):
        import re

        return bool(re.match(r"^0x[0-9a-fA-F]{40}$", address))
