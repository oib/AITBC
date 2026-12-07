"""AITBC market shared utilities (v0.6.6).

Provides:
- OfferFSM: formal offer state machine with validated transitions
- OfferStatus: offer lifecycle status enum
- BlockchainRPCClient: chain-aware blockchain RPC client for market operations
- EnergyPricing: pure energy-cost floor arithmetic and quote schema
- EVMEnergyOracle: pinned-block EVM input reader for energy quotes
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .blockchain_rpc import BlockchainRPCClient

from .energy_oracle import DEFAULT_ENERGY_PRICING_ABI, EnergyOracleError, EVMEnergyOracle
from .energy_pricing import (
    EnergyPricingError,
    EnergyProfile,
    EnergyQuote,
    EnergyRate,
    FeeModel,
    FeePolicy,
    FundingBreakdown,
    QuoteResult,
    RefusalCode,
    SettlementRoute,
    build_minimum_quote,
    compute_energy_net_units,
    compute_evm_buyer_charge,
    compute_funding_breakdown,
    compute_native_gross_units,
    compute_provider_credit_native,
    evaluate_quote,
    to_scaled,
)
from .job_routing import is_market_ipfs_escrow_rail
from .offer_fsm import OfferFSM, OfferStatus

# name -> submodule that defines it
_LAZY_EXPORTS = {
    "BlockchainRPCClient": "blockchain_rpc",
}

__all__ = [
    "BlockchainRPCClient",
    "DEFAULT_ENERGY_PRICING_ABI",
    "EnergyOracleError",
    "EnergyPricingError",
    "EnergyProfile",
    "EnergyQuote",
    "EnergyRate",
    "EVMEnergyOracle",
    "FeeModel",
    "FeePolicy",
    "FundingBreakdown",
    "is_market_ipfs_escrow_rail",
    "OfferFSM",
    "OfferStatus",
    "QuoteResult",
    "RefusalCode",
    "SettlementRoute",
    "build_minimum_quote",
    "compute_energy_net_units",
    "compute_evm_buyer_charge",
    "compute_funding_breakdown",
    "compute_native_gross_units",
    "compute_provider_credit_native",
    "evaluate_quote",
    "to_scaled",
]


def __getattr__(name: str):
    """PEP 562 lazy resolution for re-exports and submodules.

    ``blockchain_rpc`` (the chain RPC client) is re-exported lazily
    (#4449): ``import aitbc.market`` no longer pulls it for consumers
    that only need the pricing/FSM helpers. ``from aitbc.market import
    BlockchainRPCClient`` and ``aitbc.market.BlockchainRPCClient`` keep
    working — the submodule is imported on first access.
    """
    import importlib

    target = _LAZY_EXPORTS.get(name)
    if target is not None:
        value = getattr(importlib.import_module(f"{__name__}.{target}"), name)
        globals()[name] = value
        return value
    # Preserve ``aitbc.market.<submodule>`` attribute access for leaf
    # modules that were reachable once their submodule had been
    # imported anywhere.
    try:
        return importlib.import_module(f"{__name__}.{name}")
    except ModuleNotFoundError as exc:
        if exc.name == f"{__name__}.{name}":
            raise AttributeError(f"module {__name__!r} has no attribute {name!r}") from exc
        raise


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(__all__))
