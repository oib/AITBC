"""#1385: GPUService.list_gpus must upsert gpu_listings, not append duplicates.

Every ``GET /v1/gpu/`` call used to ``session.add(GPUListing(...))`` for each
remote profile unconditionally — the mirror table grew by one full copy of
the catalog per read. The remote profile list is the source of truth, so the
mirror now upserts by gpu_id.
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from decimal import Decimal
from typing import Any

import pytest
from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlmodel import SQLModel, select

import aitbc_edge.services.gpu_service as svc_mod
from aitbc_edge.schemas.gpu import GPUListing
from aitbc_edge.services.gpu_service import GPUService


class _FakeGPUServiceClient:
    """Stand-in for GPUServiceClient returning canned profiles."""

    profiles: list[dict[str, Any]] = []

    def __init__(self) -> None:
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def get_miner_gpus(self, *args: Any, **kwargs: Any) -> list[dict[str, Any]]:
        return list(self.profiles)


@pytest.fixture
async def seeded_session(monkeypatch, tmp_path):
    """In-memory sqlite session factory patched into the service."""
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/edge.db")
    async with engine.begin() as conn:
        await conn.run_sync(SQLModel.metadata.create_all)

    @asynccontextmanager
    async def fake_get_session():
        async with AsyncSession(engine) as session:
            yield session

    monkeypatch.setattr(svc_mod, "get_session", fake_get_session)

    def set_profiles(profiles: list[dict[str, Any]]) -> None:
        _FakeGPUServiceClient.profiles = profiles

    monkeypatch.setattr(svc_mod, "GPUServiceClient", _FakeGPUServiceClient)
    monkeypatch.setattr(svc_mod.settings, "edge_gpu_miner_id", "miner-1")
    set_profiles([])

    yield engine, set_profiles
    await engine.dispose()


async def _listings(engine) -> list[GPUListing]:
    async with AsyncSession(engine) as session:
        result = await session.execute(select(GPUListing))
        return list(result.scalars().all())


PROFILES = [
    {
        "id": "gpu-1",
        "model": "RTX 4090",
        "memory_gb": 24,
        "cuda_version": "12.4",
        "region": "us-east",
        "capabilities": ["inference"],
        "price_per_hour": "0.50",
        "status": "available",
    },
    {
        "id": "gpu-2",
        "model": "A100",
        "memory_gb": None,
        "cuda_version": "12.1",
        "region": "eu-west",
        "capabilities": [],
        "status": "available",
    },
]


@pytest.mark.asyncio
async def test_repeated_calls_do_not_duplicate_rows(seeded_session):
    engine, set_profiles = seeded_session
    set_profiles(PROFILES)
    service = GPUService()

    await service.list_gpus()
    await service.list_gpus()
    await service.list_gpus()

    listings = await _listings(engine)
    assert len(listings) == 2
    assert {g.gpu_id for g in listings} == {"gpu-1", "gpu-2"}


@pytest.mark.asyncio
async def test_second_call_updates_existing_row(seeded_session):
    engine, set_profiles = seeded_session
    service = GPUService()

    set_profiles(PROFILES)
    await service.list_gpus()

    updated = [dict(PROFILES[0], model="RTX 4090 Ti", memory_gb=48), PROFILES[1]]
    set_profiles(updated)
    await service.list_gpus()

    listings = {g.gpu_id: g for g in await _listings(engine)}
    assert len(listings) == 2
    assert listings["gpu-1"].model == "RTX 4090 Ti"
    assert listings["gpu-1"].memory_gb == 48
    # gpu-2 untouched by the update path beyond a refresh
    assert listings["gpu-2"].model == "A100"


@pytest.mark.asyncio
async def test_null_memory_gb_stays_null(seeded_session):
    """A profile with memory_gb: null must not be coerced to 0."""
    engine, set_profiles = seeded_session
    set_profiles(PROFILES)
    await GPUService().list_gpus()

    listings = {g.gpu_id: g for g in await _listings(engine)}
    assert listings["gpu-2"].memory_gb is None
    assert listings["gpu-1"].memory_gb == 24


@pytest.mark.asyncio
async def test_price_is_mirrored_from_profile(seeded_session):
    engine, set_profiles = seeded_session
    set_profiles(PROFILES)
    await GPUService().list_gpus()

    listings = {g.gpu_id: g for g in await _listings(engine)}
    assert listings["gpu-1"].price_per_hour == Decimal("0.50")
    assert listings["gpu-2"].price_per_hour == 0


@pytest.mark.asyncio
async def test_profile_without_id_is_not_mirrored(seeded_session):
    """No stable key -> no row; it could never be upserted or found anyway."""
    engine, set_profiles = seeded_session
    set_profiles([{"model": "Mystery GPU"}, PROFILES[0]])
    result = await GPUService().list_gpus()

    assert [row["id"] for row in result] == ["gpu-1"]
    listings = await _listings(engine)
    assert [g.gpu_id for g in listings] == ["gpu-1"]


@pytest.mark.asyncio
async def test_catalogue_uuid_is_not_an_inventory_id(seeded_session):
    engine, set_profiles = seeded_session
    set_profiles([{"hardware_uuid": "hw-9", "model": "Jetson"}])
    await GPUService().list_gpus()
    await GPUService().list_gpus()

    listings = await _listings(engine)
    assert listings == []


class _FailingGPUServiceClient:
    """Stand-in that makes every remote call fail like a dead gpu unit."""

    def __init__(self) -> None:
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def get_miner_gpus(self, *args: Any, **kwargs: Any) -> list[dict[str, Any]]:
        import httpx

        raise httpx.ConnectError("All connection attempts failed")


@pytest.mark.asyncio
async def test_list_gpus_falls_back_to_mirrored_listings(seeded_session, monkeypatch):
    """#2088: dead GPU service must not 500 — serve mirrored rows honestly."""
    engine, set_profiles = seeded_session
    await _insert_listings(
        engine,
        GPUListing(gpu_id="cgp_legacy", status="active"),
        GPUListing(gpu_id="gpu-other", miner_id="other", status="active"),
    )
    set_profiles(PROFILES)
    service = GPUService()
    out = await service.list_gpus()
    assert {g["id"] for g in out} == {"gpu-1", "gpu-2"}

    set_profiles(PROFILES[:1])
    out = await service.list_gpus()
    assert [g["id"] for g in out] == ["gpu-1"]
    assert len(await _listings(engine)) == 4

    monkeypatch.setattr(svc_mod, "GPUServiceClient", _FailingGPUServiceClient)
    out = await service.list_gpus()

    assert [g["id"] for g in out] == ["gpu-1"]
    assert all(g.get("source") == "mirror" for g in out)


async def _insert_listings(engine, *rows: GPUListing) -> None:
    async with AsyncSession(engine) as session:
        for row in rows:
            session.add(row)
        await session.commit()


def _mirror_row(
    gpu_id: str,
    *,
    status: str = "active",
    memory_gb: int | None = None,
    architecture: str | None = None,
    edge_optimized: bool | None = None,
) -> GPUListing:
    extra: dict[str, Any] = {}
    if architecture is not None:
        extra["architecture"] = architecture
    if edge_optimized is not None:
        extra["edge_optimized"] = edge_optimized
    return GPUListing(gpu_id=gpu_id, miner_id="miner-1", model=gpu_id, memory_gb=memory_gb, status=status, extra_data=extra)


@pytest.mark.asyncio
async def test_fallback_serves_only_active_rows(seeded_session, monkeypatch):
    """#2129: mirror fallback must not serve inactive/booked rows as bookable."""
    engine, _set_profiles = seeded_session
    await _insert_listings(
        engine,
        _mirror_row("gpu-active", status="active"),
        _mirror_row("gpu-inactive", status="inactive"),
        _mirror_row("gpu-booked", status="booked"),
    )
    monkeypatch.setattr(svc_mod, "GPUServiceClient", _FailingGPUServiceClient)

    out = await GPUService().list_gpus()

    assert [g["id"] for g in out] == ["gpu-active"]


@pytest.mark.asyncio
async def test_fallback_applies_min_memory_gb(seeded_session, monkeypatch):
    """#2129: min_memory_gb must filter mirror rows like the remote query."""
    engine, _set_profiles = seeded_session
    await _insert_listings(
        engine,
        _mirror_row("gpu-16", memory_gb=16),
        _mirror_row("gpu-24", memory_gb=24),
        _mirror_row("gpu-32", memory_gb=32),
        _mirror_row("gpu-unknown", memory_gb=None),
    )
    monkeypatch.setattr(svc_mod, "GPUServiceClient", _FailingGPUServiceClient)

    out = await GPUService().list_gpus(min_memory_gb=24)

    assert {g["id"] for g in out} == {"gpu-24", "gpu-32"}


@pytest.mark.asyncio
async def test_fallback_applies_architecture_filter(seeded_session, monkeypatch):
    """#2129: architecture matches the remote profile stored in extra_data."""
    engine, _set_profiles = seeded_session
    await _insert_listings(
        engine,
        _mirror_row("gpu-ampere", architecture="ampere"),
        _mirror_row("gpu-turing", architecture="turing"),
        _mirror_row("gpu-legacy"),
    )
    monkeypatch.setattr(svc_mod, "GPUServiceClient", _FailingGPUServiceClient)

    out = await GPUService().list_gpus(architecture="ampere")

    assert [g["id"] for g in out] == ["gpu-ampere"]


@pytest.mark.asyncio
async def test_fallback_applies_edge_optimized_filter(seeded_session, monkeypatch):
    """#2129: edge_optimized matches extra_data; absent reads as False."""
    engine, _set_profiles = seeded_session
    await _insert_listings(
        engine,
        _mirror_row("gpu-edge", edge_optimized=True),
        _mirror_row("gpu-plain", edge_optimized=False),
        _mirror_row("gpu-legacy"),
    )
    monkeypatch.setattr(svc_mod, "GPUServiceClient", _FailingGPUServiceClient)

    out = await GPUService().list_gpus(edge_optimized=True)
    assert [g["id"] for g in out] == ["gpu-edge"]

    out = await GPUService().list_gpus(edge_optimized=False)
    assert {g["id"] for g in out} == {"gpu-plain", "gpu-legacy"}


@pytest.mark.asyncio
async def test_inventory_is_scoped_to_configured_miner(seeded_session, monkeypatch):
    calls = []

    async def registry(self, miner_id):
        calls.append(miner_id)
        return PROFILES

    async def catalogue(self, *args):
        return [{"id": "cgp_catalogue"}]

    monkeypatch.setattr(_FakeGPUServiceClient, "get_miner_gpus", registry)
    monkeypatch.setattr(_FakeGPUServiceClient, "get_gpu_profiles", catalogue, raising=False)
    out = await GPUService().list_gpus(min_memory_gb=16)
    assert [gpu["id"] for gpu in out] == ["gpu-1"]
    assert calls == ["miner-1"]


@pytest.mark.asyncio
async def test_inventory_requires_configured_miner(seeded_session, monkeypatch):
    monkeypatch.setattr(svc_mod.settings, "edge_gpu_miner_id", "")
    with pytest.raises(HTTPException) as exc_info:
        await GPUService().list_gpus()
    assert exc_info.value.status_code == 503
