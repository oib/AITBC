"""GPU service for Edge API Service"""

from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
import httpx
from typing import Any

from fastapi import HTTPException

from aitbc.aitbc_logging import get_logger
from sqlmodel import col, select
from sqlalchemy.exc import SQLAlchemyError

from ..clients.gpu_service import GPUServiceClient
from ..config import advertised_endpoint, settings
from ..schemas.gpu import GPUListing
from ..storage import get_session

logger = get_logger(__name__)

# Expected operational failure surface: GPU-service HTTP calls, market
# advertise POSTs, and the sqlmodel fallback reads.
_OPS_ERRORS = (
    httpx.HTTPError,
    SQLAlchemyError,
    OSError,
    ValueError,
    TypeError,
    KeyError,
    AttributeError,
    ArithmeticError,
    TimeoutError,
)


def _profile_price(profile: dict[str, Any]) -> Decimal:
    """Best-effort Decimal price; unparseable/missing values mirror as 0."""
    raw = profile.get("price_per_hour")
    if raw in (None, ""):
        return Decimal("0")
    try:
        return Decimal(str(raw))
    except (InvalidOperation, ValueError):
        return Decimal("0")


def _inventory_miner_id() -> str:
    miner_id = settings.edge_gpu_miner_id.strip()
    if not miner_id:
        raise HTTPException(status_code=503, detail="Edge GPU inventory miner is not configured")
    return miner_id


def _matches_gpu_filters(
    gpu: dict[str, Any], architecture: str | None, edge_optimized: bool | None, min_memory_gb: int | None
) -> bool:
    return (
        (architecture is None or gpu.get("architecture") == architecture)
        and (edge_optimized is None or bool(gpu.get("edge_optimized", False)) == edge_optimized)
        and (min_memory_gb is None or (gpu.get("memory_gb") is not None and gpu["memory_gb"] >= min_memory_gb))
    )


class GPUService:
    """Service for GPU operations"""

    @staticmethod
    async def _registered_gpus(miner_id: str) -> list[dict[str, Any]]:
        async with GPUServiceClient() as gpu_client:
            rows = await gpu_client.get_miner_gpus(miner_id)
        return [row for row in rows if isinstance(row.get("id"), str) and row["id"]]

    async def list_gpus(
        self, architecture: str | None = None, edge_optimized: bool | None = None, min_memory_gb: int | None = None
    ) -> list[dict[str, Any]]:
        """List registered node inventory, falling back to mirrored listings."""
        miner_id = _inventory_miner_id()
        try:
            profiles = await self._registered_gpus(miner_id)
        except _OPS_ERRORS as e:
            if isinstance(e, httpx.HTTPStatusError) and e.response.status_code in (401, 403):
                raise
            # GPU service down (e.g. unit inactive on a shop node): serve the
            # mirrored gpu_listings rows instead of a bare 500 (#2088).
            logger.warning("GPU service unreachable (%s); serving mirrored listings", e)
            return await self._mirrored_listings(miner_id, architecture, edge_optimized, min_memory_gb)

        await self._mirror_registry(miner_id, profiles)
        return [profile for profile in profiles if _matches_gpu_filters(profile, architecture, edge_optimized, min_memory_gb)]

    async def _mirror_registry(self, miner_id: str, profiles: list[dict[str, Any]]) -> None:
        # Mirror the full registry snapshot before applying response filters.
        async with get_session() as session:
            existing = {
                g.gpu_id: g
                for g in (await session.execute(select(GPUListing).where(col(GPUListing.miner_id) == miner_id)))
                .scalars()
                .all()
            }

            for profile in profiles:
                gpu_id = profile["id"]
                fields = {
                    "miner_id": miner_id,
                    "status": "active" if profile.get("status") in ("available", "online") else "inactive",
                    "model": profile.get("model", "Unknown"),
                    "price_per_hour": _profile_price(profile),
                    "memory_gb": profile.get("memory_gb"),
                    "cuda_version": profile.get("cuda_version", ""),
                    "region": profile.get("region", ""),
                    "capabilities": profile.get("capabilities", []),
                    "extra_data": profile,
                }
                listing = existing.pop(gpu_id, None)
                if listing is None:
                    session.add(GPUListing(gpu_id=gpu_id, **fields))
                else:
                    for key, value in fields.items():
                        setattr(listing, key, value)
                    listing.updated_at = datetime.now(UTC)
            for stale in existing.values():
                stale.status = "inactive"
            await session.commit()

    async def _mirrored_listings(
        self,
        miner_id: str,
        architecture: str | None = None,
        edge_optimized: bool | None = None,
        min_memory_gb: int | None = None,
    ) -> list[dict[str, Any]]:
        """Return gpu_listings rows shaped like remote GPU profiles.

        The mirror is a degraded read, so it must not widen the result set
        beyond what the caller asked for (#2129): only ``active`` rows are
        served, ``memory_gb`` is filtered in SQL like the remote query, and
        ``architecture``/``edge_optimized`` are matched against the remote
        profile stored in ``extra_data``.
        """
        async with get_session() as session:
            stmt = select(GPUListing).where(col(GPUListing.miner_id) == miner_id, col(GPUListing.status) == "active")
            if min_memory_gb is not None:
                stmt = stmt.where(col(GPUListing.memory_gb) >= min_memory_gb)
            result = await session.execute(stmt)
            rows = result.scalars().all()
        listings = []
        for g in rows:
            extra = g.extra_data or {}
            if architecture is not None and extra.get("architecture") != architecture:
                continue
            if edge_optimized is not None and bool(extra.get("edge_optimized", False)) != edge_optimized:
                continue
            listings.append(
                {
                    "id": g.gpu_id,
                    "model": g.model,
                    "price_per_hour": str(g.price_per_hour),
                    "memory_gb": g.memory_gb,
                    "cuda_version": g.cuda_version,
                    "region": g.region,
                    "capabilities": g.capabilities,
                    "status": g.status,
                    "source": "mirror",
                }
            )
        return listings

    async def get_gpu_listing(self, gpu_id: str) -> dict[str, Any] | None:
        """Get one registered inventory GPU, with mirror fallback."""
        miner_id = _inventory_miner_id()
        try:
            profiles = await self._registered_gpus(miner_id)
            for profile in profiles:
                if profile["id"] == gpu_id:
                    return profile
            return None
        except _OPS_ERRORS as exc:
            if isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code in (401, 403):
                raise
            async with get_session() as session:
                result = await session.execute(
                    select(GPUListing).where(
                        col(GPUListing.miner_id) == miner_id,
                        col(GPUListing.gpu_id) == gpu_id,
                        col(GPUListing.status) == "active",
                    )
                )
                gpu = result.scalar_one_or_none()
                if gpu:
                    return {
                        "id": gpu.gpu_id,
                        "model": gpu.model,
                        "memory_gb": gpu.memory_gb,
                        "cuda_version": gpu.cuda_version,
                        "region": gpu.region,
                        "capabilities": gpu.capabilities,
                        "extra_data": gpu.extra_data,
                    }
            return None

    async def remove_gpu_listing(self, gpu_id: str) -> bool:
        """Remove GPU listing from database"""
        from sqlmodel import delete

        async with get_session() as session:
            stmt = delete(GPUListing).where(GPUListing.gpu_id == gpu_id)  # type: ignore[arg-type]
            result = await session.execute(stmt)
            await session.commit()
            return bool(result.rowcount > 0)  # type: ignore[attr-defined]

    async def scan_gpus(self, miner_id: str) -> dict[str, Any]:
        """Scan GPUs via GPU service"""
        async with GPUServiceClient() as gpu_client:
            result = await gpu_client.scan_gpus(miner_id)
        return result

    async def get_gpu_metrics(self, gpu_id: str, limit: int = 100) -> list[dict[str, Any]]:
        """Get GPU metrics via GPU service"""
        async with GPUServiceClient() as gpu_client:
            metrics = await gpu_client.get_gpu_metrics(gpu_id, limit)
        return metrics

    @staticmethod
    def _advertise_identity(node_id: str, endpoint: str) -> dict[str, Any]:
        """#2621: sign the advertisement with the node's wallet when a key
        is configured (``EDGE_WALLET_PRIVATE_KEY`` /
        ``AITBC_WALLET_PRIVATE_KEY`` + ``CHAIN_ID``). Returns ``{}`` when
        no key is resolvable — the market then refuses the write for
        non-operator callers, which is the intended fail-closed behavior.
        """
        import os
        import time

        from aitbc.crypto.crypto import derive_ethereum_address, sign_transaction_data
        from aitbc.market.job_request_signature import jobs_request_message
        from aitbc.utils import resolve_secret

        private_key = resolve_secret("EDGE_WALLET_PRIVATE_KEY") or resolve_secret("AITBC_WALLET_PRIVATE_KEY")
        chain_id = os.getenv("CHAIN_ID")
        if not private_key or not chain_id:
            return {}
        address = derive_ethereum_address(private_key)
        issued_at = int(time.time())
        message = jobs_request_message(
            address,
            chain_id,
            issued_at,
            "/v1/market/edge-advertise",
            binding={"node_id": node_id, "endpoint": endpoint},
        )
        return {
            "signer_address": address,
            "chain_id": chain_id,
            "issued_at": issued_at,
            "signature": sign_transaction_data(message, private_key),
        }

    async def advertise_to_market(self) -> dict[str, Any]:
        """Advertise this edge node's GPU capabilities to the market (v0.6.6).

        POSTs the registered GPU inventory to the market service so
        that the market can include edge-hosted GPUs in offer discovery.
        #2621: the advertisement is signed with the node wallet when
        ``EDGE_WALLET_PRIVATE_KEY``/``AITBC_WALLET_PRIVATE_KEY`` is
        configured — unsigned writes are refused for non-operator callers.
        #3733: the call carries ``X-Api-Key`` (``MARKET_OPERATOR_API_KEY``
        preferred, ``MARKET_API_KEY`` fallback) — the route sits behind
        ``require_market_api_key`` and a bare POST was always refused. A
        refused advertisement propagates the upstream status instead of
        masquerading as a soft ``failed`` result.
        """
        import os
        import socket

        import httpx
        from fastapi import HTTPException

        profiles = await self._registered_gpus(_inventory_miner_id())
        node_id = os.getenv("EDGE_NODE_ID", os.getenv("NODE_ID", f"edge-{socket.gethostname()}"))
        endpoint = advertised_endpoint()
        payload = {
            "node_id": node_id,
            "endpoint": endpoint,
            "node_type": "edge",
            "service": "aitbc-edge",
            "gpu_count": len(profiles),
            "gpus": [
                {
                    "model": p.get("model", "Unknown"),
                    "memory_gb": p.get("memory_gb", 0),
                    "price_per_hour": str(_profile_price(p)),
                    "region": p.get("region", ""),
                    "capabilities": p.get("capabilities", []),
                }
                for p in profiles
            ],
        }
        payload.update(self._advertise_identity(node_id, endpoint))
        headers = {"X-Api-Key": settings.market_api_key} if settings.market_api_key else None
        try:
            async with httpx.AsyncClient(timeout=10) as client:
                resp = await client.post(
                    f"{settings.market_url}/v1/market/edge-advertise",
                    json=payload,
                    headers=headers,
                )
            if resp.status_code >= 400:
                # #3733: surface the refusal (401 missing key, 403 bad
                # identity, 400 bad endpoint) — a 200 "failed" body hid
                # the misconfiguration forever.
                logger.warning(
                    "Market refused edge advertisement: HTTP %s %s",
                    resp.status_code,
                    resp.text[:200],
                )
                raise HTTPException(
                    status_code=resp.status_code,
                    detail=f"market refused edge advertisement: {resp.text[:300]}",
                )
            return {"status": "advertised", "gpu_count": len(profiles), "response": resp.json()}
        except _OPS_ERRORS as e:
            logger.warning("Failed to advertise to market: %s", e)
            return {"status": "failed", "error": str(e), "gpu_count": len(profiles)}
