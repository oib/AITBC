"""AITBC exception hierarchy.

This is the single source of truth. ``aitbc.exceptions`` re-exports these same
class objects, so ``aitbc.exceptions.NetworkError is aitbc_errors.NetworkError``
and existing ``except`` handlers keep working.

This package has no dependencies and must keep it that way -- see README.
"""

__all__ = [
    "AITBCError",
    "ConfigurationError",
    "NetworkError",
    "AuthenticationError",
    "EncryptionError",
    "DatabaseError",
    "ValidationError",
    "BridgeError",
    "RetryError",
    "CircuitBreakerOpenError",
    "RateLimitError",
    "AmbiguousRequestError",
]


class AITBCError(Exception):
    """Base exception for all AITBC errors"""

    pass


class ConfigurationError(AITBCError):
    """Raised when configuration is invalid or missing"""

    pass


class NetworkError(AITBCError):
    """Raised when network operations fail"""

    pass


class AuthenticationError(AITBCError):
    """Raised when authentication fails"""

    pass


class EncryptionError(AITBCError):
    """Raised when encryption or decryption fails"""

    pass


class DatabaseError(AITBCError):
    """Raised when database operations fail"""

    pass


class ValidationError(AITBCError):
    """Raised when input validation fails"""

    pass


class BridgeError(AITBCError):
    """Base exception for bridge errors"""

    pass


class RetryError(AITBCError):
    """Raised when retry attempts are exhausted"""

    pass


class CircuitBreakerOpenError(AITBCError):
    """Raised when circuit breaker is open and requests are rejected"""

    pass


class RateLimitError(AITBCError):
    """Raised when rate limit is exceeded"""

    pass


class AmbiguousRequestError(NetworkError):
    """A non-idempotent request may have reached the server, but the outcome
    is unknown (post-send failure or an error response). The caller must
    reconcile state rather than blindly retry.

    Subclasses NetworkError so existing ``except NetworkError`` handlers keep
    working; callers that need to distinguish "definitely never sent" from
    "outcome unknown" catch this type specifically.
    """

    pass
