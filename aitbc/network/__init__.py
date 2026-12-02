"""
Network utilities for AITBC
Provides HTTP client and Web3 utilities

The re-exports below are resolved lazily (PEP 562, #3883): ``import
aitbc.network`` no longer pulls requests/httpx/web3-support modules for
consumers that only need a leaf such as ``url_safety`` or ``retry_policy``.
``from aitbc.network import X`` and ``aitbc.network.X`` attribute access keep
working — the owning submodule is imported on first access. The TYPE_CHECKING
imports keep every re-export fully typed for mypy.
"""

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .client import AITBCHTTPClient, AsyncAITBCHTTPClient
    from .compression import (
        PayloadTooLargeError,
        compress,
        compress_json,
        compression_ratio,
        decompress,
        decompress_json,
    )
    from .http_pool import SharedHttpClient
    from .island_registry import IslandRegistry, IslandRegistryEntry
    from .port_allocator import PortAllocationError, PortAllocator
    from .subscription_manager import (
        SubscriptionClientProtocol,
        SubscriptionEntry,
        SubscriptionManager,
    )
    from .web3_utils import Web3Client, create_web3_client

# name -> submodule that defines it
_LAZY_EXPORTS = {
    "AITBCHTTPClient": "client",
    "AsyncAITBCHTTPClient": "client",
    "PayloadTooLargeError": "compression",
    "compress": "compression",
    "compress_json": "compression",
    "compression_ratio": "compression",
    "decompress": "compression",
    "decompress_json": "compression",
    "SharedHttpClient": "http_pool",
    "IslandRegistry": "island_registry",
    "IslandRegistryEntry": "island_registry",
    "PortAllocationError": "port_allocator",
    "PortAllocator": "port_allocator",
    "SubscriptionClientProtocol": "subscription_manager",
    "SubscriptionEntry": "subscription_manager",
    "SubscriptionManager": "subscription_manager",
    "Web3Client": "web3_utils",
    "create_web3_client": "web3_utils",
}

__all__ = [
    "AITBCHTTPClient",
    "AsyncAITBCHTTPClient",
    "IslandRegistry",
    "IslandRegistryEntry",
    "PortAllocationError",
    "PortAllocator",
    "SharedHttpClient",
    "SubscriptionClientProtocol",
    "SubscriptionEntry",
    "SubscriptionManager",
    "Web3Client",
    "compress",
    "compress_json",
    "compression_ratio",
    "create_web3_client",
    "decompress",
    "decompress_json",
    "PayloadTooLargeError",
]


def __getattr__(name: str):
    """PEP 562 lazy resolution for re-exports and submodules."""
    import importlib

    target = _LAZY_EXPORTS.get(name)
    if target is not None:
        value = getattr(importlib.import_module(f"{__name__}.{target}"), name)
        globals()[name] = value
        return value
    # Preserve ``aitbc.network.<submodule>`` attribute access for leaf
    # modules (url_safety, circuit_breaker, retry_policy, ...) that were
    # reachable once their submodule had been imported anywhere.
    try:
        return importlib.import_module(f"{__name__}.{name}")
    except ModuleNotFoundError as exc:
        if exc.name == f"{__name__}.{name}":
            raise AttributeError(f"module {__name__!r} has no attribute {name!r}") from exc
        raise


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(__all__))
