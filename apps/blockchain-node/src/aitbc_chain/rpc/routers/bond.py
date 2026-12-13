"""Bond router."""

from typing import Any
from collections.abc import Callable

from fastapi import APIRouter, HTTPException, Request

from aitbc.rate_limiting import rate_limit

from ...logger import get_logger

_logger = get_logger(__name__)

router = APIRouter(prefix="/bond", tags=["bond"])

get_bond: Callable[..., Any] | None = None
get_bond_addresses: Callable[..., Any] | None = None
list_bonds: Callable[..., Any] | None = None

try:
    from ..bond import get_bond, get_bond_addresses, list_bonds
except ImportError as e:
    _logger.error("Bond module not available: %s — bond endpoints will return 503", e)


# Registered before /{bond_id} so the literal path wins the route match.
@router.get("/addresses", summary="Get bond escrow and burn addresses")
@rate_limit(rate=100, per=60)
def get_bond_addresses_route(request: Request) -> dict[str, Any]:
    if get_bond_addresses is None:
        raise HTTPException(status_code=503, detail="Bond module not available")
    return get_bond_addresses(request)  # type: ignore[no-any-return]


@router.get("/{bond_id}", summary="Get bond by ID")
@rate_limit(rate=100, per=60)
def get_bond_route(request: Request, bond_id: str, chain_id: str | None = None) -> dict[str, Any]:
    if get_bond is None:
        raise HTTPException(status_code=503, detail="Bond module not available")
    return get_bond(request, bond_id, chain_id)  # type: ignore[no-any-return]


@router.get("/provider/{provider}", summary="List bonds for a provider")
@rate_limit(rate=100, per=60)
def list_bonds_route(request: Request, provider: str, chain_id: str | None = None) -> dict[str, Any]:
    if list_bonds is None:
        raise HTTPException(status_code=503, detail="Bond module not available")
    return list_bonds(request, provider, chain_id)  # type: ignore[no-any-return]
