"""
AITBC Shared Package
Shared ORM models, utilities, and configuration for AITBC applications

``.models`` and ``.orm`` pull in sqlmodel/sqlalchemy (~17MiB); they are
resolved lazily (PEP 562, #3883) so consumers that only need
``DatabaseConfig``/``ServiceSettings`` — e.g. the wallet, whose ledger is
raw sqlite3 — do not pay for the ORM stack. ``from aitbc_shared import X``
and ``aitbc_shared.models``/``aitbc_shared.orm`` attribute access keep
working: the owning submodule is imported on first access.
"""

import importlib
from typing import TYPE_CHECKING

from .core.config import DatabaseConfig, ServiceSettings

if TYPE_CHECKING:
    from .models import JobPayment, MarketOffer, PaymentEscrow, ReputationDTO
    from .orm import get_engine, get_session, init_db

# name -> submodule that defines it
_LAZY_EXPORTS = {
    "JobPayment": "models",
    "MarketOffer": "models",
    "PaymentEscrow": "models",
    "ReputationDTO": "models",
    "get_engine": "orm",
    "get_session": "orm",
    "init_db": "orm",
}

# Submodules that ``import aitbc_shared`` used to import eagerly.
_LAZY_SUBMODULES = frozenset({"models", "orm"})

__all__ = [
    # Config
    "DatabaseConfig",
    "ServiceSettings",
    # Models
    "MarketOffer",
    "JobPayment",
    "PaymentEscrow",
    "ReputationDTO",
    # ORM utilities
    "get_engine",
    "get_session",
    "init_db",
]


def __getattr__(name: str):
    """PEP 562 lazy resolution for the ORM-backed re-exports."""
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
