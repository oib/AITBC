"""AITBC Package - Centralized utilities for AITBC applications."""

from __future__ import annotations

from ._version import __version__
from .aitbc_logging import configure_logging, get_blockchain_logger, get_logger, setup_logger
from .utils.chain_id import DEFAULT_CHAIN_ID, default_chain_id, resolve_chain_id
from .constants import (
    AGENT_COORDINATOR_PORT,
    AITBC_HOME,
    BLOCKCHAIN_DATA_DIR,
    BLOCKCHAIN_P2P_PORT,
    BLOCKCHAIN_RPC_PORT,
    CONFIG_DIR,
    DATA_DIR,
    ENV_FILE,
    KEYSTORE_DIR,
    LOG_DIR,
    MARKET_DATA_DIR,
    MARKET_PORT,
    NODE_ENV_FILE,
    PACKAGE_VERSION,
    REPO_DIR,
)
from .exceptions import (
    AITBCError,
    AuthenticationError,
    BridgeError,
    CircuitBreakerOpenError,
    ConfigurationError,
    DatabaseError,
    EncryptionError,
    NetworkError,
    RateLimitError,
    RetryError,
    ValidationError,
)
# ``.network`` (requests/httpx-backed HTTP clients) and ``.middleware``
# (FastAPI middleware, incl. prometheus_client metrics) are imported lazily:
# every ``import aitbc.<submodule>`` pays for ``aitbc/__init__.py``, and most
# consumers never touch the HTTP client or ASGI middleware (#3883).
# ``__getattr__`` below resolves the re-exported names and the two submodule
# attributes on first access, so ``from aitbc import AITBCHTTPClient`` and
# ``aitbc.network`` keep working exactly as before. The TYPE_CHECKING imports
# keep the re-exported names fully typed for mypy without paying the runtime
# import cost.

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .middleware import (
        ErrorHandlerMiddleware,
        PerformanceLoggingMiddleware,
        RequestIDMiddleware,
        RequestValidationMiddleware,
    )
    from .network import AITBCHTTPClient

from .utils.env import (
    get_bool_env_var,
    get_env_var,
    get_float_env_var,
    get_int_env_var,
    get_list_env_var,
    get_required_env_var,
)
from .utils.paths import (
    ensure_dir,
    ensure_file_dir,
    get_blockchain_data_path,
    get_config_path,
    get_data_path,
    get_keystore_path,
    get_log_path,
    get_market_data_path,
    get_repo_path,
    resolve_path,
)

__all__ = [
    "AGENT_COORDINATOR_PORT",
    "AITBC_HOME",
    "BLOCKCHAIN_DATA_DIR",
    "BLOCKCHAIN_P2P_PORT",
    "BLOCKCHAIN_RPC_PORT",
    "DEFAULT_CHAIN_ID",
    "default_chain_id",
    "CONFIG_DIR",
    "DATA_DIR",
    "ENV_FILE",
    "KEYSTORE_DIR",
    "LOG_DIR",
    "MARKET_DATA_DIR",
    "MARKET_PORT",
    "NODE_ENV_FILE",
    "PACKAGE_VERSION",
    "REPO_DIR",
    "AITBCError",
    "AuthenticationError",
    "BridgeError",
    "CircuitBreakerOpenError",
    "ConfigurationError",
    "DatabaseError",
    "EncryptionError",
    "ErrorHandlerMiddleware",
    "NetworkError",
    "PerformanceLoggingMiddleware",
    "RateLimitError",
    "RequestIDMiddleware",
    "RequestValidationMiddleware",
    "RetryError",
    "ValidationError",
    "AITBCHTTPClient",
    "__version__",
    "configure_logging",
    "ensure_dir",
    "ensure_file_dir",
    "get_blockchain_data_path",
    "get_blockchain_logger",
    "get_bool_env_var",
    "get_config_path",
    "get_data_path",
    "get_env_var",
    "get_float_env_var",
    "get_int_env_var",
    "get_keystore_path",
    "get_list_env_var",
    "get_log_path",
    "get_logger",
    "get_market_data_path",
    "get_repo_path",
    "get_required_env_var",
    "resolve_chain_id",
    "resolve_path",
    "setup_logger",
]

# Re-exported names whose owning submodule is imported on first access.
_LAZY_EXPORTS = {
    "AITBCHTTPClient": "network",
    "ErrorHandlerMiddleware": "middleware",
    "PerformanceLoggingMiddleware": "middleware",
    "RequestIDMiddleware": "middleware",
    "RequestValidationMiddleware": "middleware",
}

# Submodules that ``import aitbc`` used to import eagerly; keep them
# resolvable as attributes (``aitbc.network``, ``aitbc.middleware``).
_LAZY_SUBMODULES = frozenset({"network", "middleware"})


def __getattr__(name: str):
    """PEP 562 lazy resolution for the heavy re-exports (#3883)."""
    import importlib

    target = _LAZY_EXPORTS.get(name)
    if target is not None:
        value = getattr(importlib.import_module(f"{__name__}.{target}"), name)
        globals()[name] = value
        return value
    if name in _LAZY_SUBMODULES:
        return importlib.import_module(f"{__name__}.{name}")
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(__all__))
