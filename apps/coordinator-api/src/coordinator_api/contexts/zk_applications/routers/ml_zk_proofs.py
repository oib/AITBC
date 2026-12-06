"""Retired ML proof endpoints; the experimental circuits do not bind a claimed run."""

from typing import Any

from fastapi import APIRouter, HTTPException, Request

from aitbc.rate_limiting import rate_limit

router = APIRouter(prefix="/ml-zk", tags=["ml-zk"])


@router.post("/prove/training", status_code=410, deprecated=True, summary="ML proof endpoint retired")
@router.post("/prove/modular", status_code=410, deprecated=True, summary="ML proof endpoint retired")
@router.post("/verify/training", status_code=410, deprecated=True, summary="ML proof endpoint retired")
@router.post("/verify/inference", status_code=410, deprecated=True, summary="ML proof endpoint retired")
@rate_limit(rate=20, per=60)
# (always raises; the rate_limit wrapper awaits a coroutine)
async def retired_ml_proof(request: Request) -> None:  # ratchet: fake-async
    """The legacy circuits do not bind proofs to a specific training or inference run."""
    raise HTTPException(status_code=410, detail="ML proof endpoints are retired because proofs do not bind a specific run")


@router.get("/circuits")
@rate_limit(rate=200, per=60)
# (static data; the rate_limit wrapper awaits a coroutine)
async def list_ml_circuits(request: Request) -> dict[str, Any]:  # ratchet: fake-async
    """List available ML ZK circuits. No circuits are offered."""
    return {"circuits": [], "count": 0}
