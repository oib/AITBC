"""GPU operations router for Edge API Service"""

from typing import Annotated, Any

import httpx
from fastapi import APIRouter, Depends, HTTPException, Query

from aitbc.auth import AdminDep, AuthDep
from pydantic import BaseModel

from ..services.gpu_service import GPUService

router = APIRouter()


class ScanGPUsRequest(BaseModel):
    """Request model for scanning GPUs"""

    miner_id: str


def get_gpu_service() -> GPUService:
    """Dependency injection for GPU service"""
    return GPUService()


def _gpu_upstream_error(operation: str, exc: httpx.HTTPStatusError) -> HTTPException:
    upstream = exc.response.status_code
    return HTTPException(
        # #3727: propagate upstream 501 as an honest unimplemented response;
        # other upstream 5xx faults are bad-gateway failures here.
        status_code=upstream if 400 <= upstream < 500 or upstream == 501 else 502,
        detail=f"GPU service {operation} failed (HTTP {upstream})",
    )


@router.get("/")
async def list_gpus(
    _user: AuthDep,
    svc: Annotated[GPUService, Depends(get_gpu_service)],
    architecture: str | None = None,
    edge_optimized: bool | None = None,
    min_memory_gb: int | None = None,
) -> dict[str, Any]:
    """List all GPUs"""
    try:
        gpus = await svc.list_gpus(architecture=architecture, edge_optimized=edge_optimized, min_memory_gb=min_memory_gb)
    except httpx.HTTPStatusError as exc:
        raise _gpu_upstream_error("list", exc) from exc
    return {"gpus": gpus, "total": len(gpus)}


@router.get("/{gpu_id}")
async def get_gpu_listing(_user: AuthDep, gpu_id: str, svc: Annotated[GPUService, Depends(get_gpu_service)]) -> Any:
    """Get GPU listing details"""
    try:
        gpu = await svc.get_gpu_listing(gpu_id)
    except httpx.HTTPStatusError as exc:
        raise _gpu_upstream_error("detail", exc) from exc
    if gpu is None:
        raise HTTPException(status_code=404, detail=f"GPU {gpu_id} not found")
    return gpu


@router.delete("/{gpu_id}")
async def remove_gpu_listing(
    _admin: AdminDep, gpu_id: str, svc: Annotated[GPUService, Depends(get_gpu_service)]
) -> dict[str, str]:
    """Remove GPU listing"""
    success = await svc.remove_gpu_listing(gpu_id)
    if success:
        return {"message": f"GPU {gpu_id} removed"}
    else:
        raise HTTPException(status_code=404, detail=f"GPU {gpu_id} not found")


@router.post("/scan")
async def scan_gpus(_admin: AdminDep, request: ScanGPUsRequest, svc: Annotated[GPUService, Depends(get_gpu_service)]) -> Any:
    """Scan GPUs for a miner"""
    try:
        result = await svc.scan_gpus(request.miner_id)
    except httpx.HTTPStatusError as exc:
        raise _gpu_upstream_error("scan", exc) from exc
    return result


@router.get("/{gpu_id}/metrics")
async def get_gpu_metrics(
    _user: AuthDep,
    gpu_id: str,
    svc: Annotated[GPUService, Depends(get_gpu_service)],
    limit: Annotated[int, Query(ge=1, le=1000)] = 100,
) -> dict[str, Any]:
    """Get GPU metrics"""
    try:
        metrics = await svc.get_gpu_metrics(gpu_id, limit)
    except httpx.HTTPStatusError as exc:
        raise _gpu_upstream_error("metrics", exc) from exc
    return {"gpu_id": gpu_id, "metrics": metrics, "total": len(metrics)}


@router.post("/advertise")
async def advertise_to_market(_admin: AdminDep, svc: Annotated[GPUService, Depends(get_gpu_service)]) -> Any:
    """Advertise this edge node's GPU capabilities to the market (v0.6.6)."""
    try:
        result = await svc.advertise_to_market()
    except httpx.HTTPStatusError as exc:
        raise _gpu_upstream_error("advertise", exc) from exc
    return result
