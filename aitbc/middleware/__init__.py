"""
Shared middleware for AITBC services
"""

from typing import TYPE_CHECKING

from .correlation import CorrelationIDMiddleware
from .cors import setup_cors
from .error_handler import ErrorHandlerMiddleware
from .legacy_paths import MARKETPLACE_PATH_ALIASES, LegacyPathRewriteMiddleware
from .performance import PerformanceLoggingMiddleware
from .request_id import RequestIDMiddleware
from .validation import RequestValidationMiddleware, register_request_validation_error_handler

# ``prometheus_metrics`` pulls in ``prometheus_client``; only coordinator-api
# mounts ``PrometheusMetricsMiddleware``, so it is resolved lazily (#3883)
# instead of costing every API service the import. The TYPE_CHECKING import
# keeps the re-export fully typed for mypy.

if TYPE_CHECKING:
    from .prometheus_metrics import PrometheusMetricsMiddleware

__all__ = [
    "CorrelationIDMiddleware",
    "MARKETPLACE_PATH_ALIASES",
    "ErrorHandlerMiddleware",
    "LegacyPathRewriteMiddleware",
    "PerformanceLoggingMiddleware",
    "PrometheusMetricsMiddleware",
    "RequestIDMiddleware",
    "RequestValidationMiddleware",
    "register_request_validation_error_handler",
    "setup_cors",
]


def __getattr__(name: str):
    """PEP 562 lazy resolution for the prometheus-backed middleware."""
    if name == "PrometheusMetricsMiddleware":
        from .prometheus_metrics import PrometheusMetricsMiddleware

        globals()[name] = PrometheusMetricsMiddleware
        return PrometheusMetricsMiddleware
    if name == "prometheus_metrics":
        import importlib

        return importlib.import_module(f"{__name__}.{name}")
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(__all__))
