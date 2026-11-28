"""AITBC SDK exception types.

These subclass the canonical ``aitbc_errors`` hierarchy so callers can
catch SDK failures with either the SDK types or the shared core types —
``except aitbc_errors.NetworkError`` catches ``AITBCConnectionError``.
"""

from __future__ import annotations

from aitbc_errors import AITBCError as _CoreAITBCError
from aitbc_errors import NetworkError as _CoreNetworkError
from aitbc_errors import RateLimitError as _CoreRateLimitError


class AITBCError(_CoreAITBCError):
    """Base exception for all AITBC SDK errors."""


class AITBCConnectionError(AITBCError, _CoreNetworkError):
    """Raised when the SDK cannot reach the coordinator API."""


class AITBCRateLimitError(AITBCError, _CoreRateLimitError):
    """Raised when a request is rate limited by the coordinator API."""
