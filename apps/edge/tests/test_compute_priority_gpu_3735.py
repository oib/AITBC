"""#3735 pins — compute priority/gpu_id are real inputs, queue read is bounded.

Before the fix: ``priority`` was a free-form string stored and never read,
``gpu_id`` accepted any value (the ollama executor runs locally regardless),
and ``process_queued_requests`` loaded every queued row each poll.
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlmodel import SQLModel

import aitbc_edge.services.compute_worker as worker_mod
import aitbc_edge.services.gpu_service as gpu_svc_mod
import aitbc_edge.services.serve_service as serve_svc_mod
from aitbc_edge.routers.serve import SubmitComputeRequest
from aitbc_edge.schemas.gpu import GPUListing
from aitbc_edge.schemas.serve import ComputeRequest
from aitbc_edge.services.compute_worker import process_queued_requests
from aitbc_edge.services.serve_service import ServeService

# getattr so the pin still *runs* against pre-fix code (where the exception
# class does not exist) and fails on the route's actual behavior instead of
# dying at import.
UnknownGpuError = getattr(serve_svc_mod, "UnknownGpuError", RuntimeError)


@pytest.fixture
async def engine(tmp_path):
    eng = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/edge.db")
    async with eng.begin() as conn:
        await conn.run_sync(SQLModel.metadata.create_all)
    yield eng
    await eng.dispose()


@pytest.fixture(autouse=True)
def inventory_miner_id(monkeypatch):
    monkeypatch.setattr(gpu_svc_mod.settings, "edge_gpu_miner_id", "shop")


def _patch_sessions(monkeypatch, engine, *modules):
    @asynccontextmanager
    async def fake_get_session():
        async with AsyncSession(engine) as session:
            yield session

    for mod in modules:
        monkeypatch.setattr(mod, "get_session", fake_get_session)


def _patch_gpu_inventory(monkeypatch, rows=(), error=None):
    """Patch live inventory for both the new and pre-respin lookup paths.

    ``get_gpu_profiles`` deliberately exposes an unrelated catalog entry: the
    pre-respin implementation trusted that catalog, so mutation testing can
    reach the acceptance bug instead of dying on a missing method.
    """

    class _InventoryClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        async def get_miner_gpus(self, miner_id):
            assert miner_id == "shop"
            if error is not None:
                raise error
            return list(rows)

        async def get_gpu_profiles(self):
            return [{"id": "gpu-catalog"}]

    monkeypatch.setattr(gpu_svc_mod, "GPUServiceClient", lambda *a, **k: _InventoryClient(), raising=False)
    monkeypatch.setattr(serve_svc_mod, "GPUServiceClient", lambda *a, **k: _InventoryClient(), raising=False)


async def _add_gpu_listing(engine, gpu_id, miner_id="", status="active"):
    async with AsyncSession(engine) as session:
        session.add(GPUListing(gpu_id=gpu_id, miner_id=miner_id, status=status, model="H100"))
        await session.commit()


async def _add_request(engine, request_id, priority, created_at):
    async with AsyncSession(engine) as session:
        session.add(
            ComputeRequest(
                request_id=request_id,
                gpu_id="gpu-1",
                model_name="m",
                input_data={},
                priority=priority,
                status="queued",
                created_at=created_at,
                updated_at=created_at,
            )
        )
        await session.commit()


# --- priority validation -------------------------------------------------------


def test_priority_accepts_only_known_levels():
    for level in ("low", "normal", "high", "urgent"):
        assert SubmitComputeRequest(gpu_id="g", model_name="m", input_data={}, priority=level).priority == level
    with pytest.raises(ValidationError):
        SubmitComputeRequest(gpu_id="g", model_name="m", input_data={}, priority="whenever")
    with pytest.raises(ValidationError):
        SubmitComputeRequest(gpu_id="g", model_name="m", input_data={}, priority="")


# --- gpu_id validation ---------------------------------------------------------


@pytest.mark.asyncio
async def test_submit_outage_accepts_only_same_miner_active_mirror(monkeypatch, engine):
    _patch_sessions(monkeypatch, engine, gpu_svc_mod, serve_svc_mod)
    _patch_gpu_inventory(monkeypatch, error=httpx.ConnectError("gpu service down"))
    await _add_gpu_listing(engine, "gpu-real", miner_id="shop", status="active")
    await _add_gpu_listing(engine, "gpu-foreign", miner_id="other", status="active")
    await _add_gpu_listing(engine, "gpu-unscoped", miner_id="", status="active")
    await _add_gpu_listing(engine, "gpu-inactive", miner_id="shop", status="inactive")

    svc = ServeService()
    for gpu_id in ("gpu-foreign", "gpu-unscoped", "gpu-inactive", "gpu-ghost"):
        with pytest.raises(UnknownGpuError):
            await svc.submit_compute_request(gpu_id, "m", {})
    ok = await svc.submit_compute_request("gpu-real", "m", {})
    assert ok["success"] is True


@pytest.mark.asyncio
async def test_submit_healthy_inventory_is_authoritative(monkeypatch, engine):
    """A successful live inventory answer does not fall back to stale mirror rows."""
    _patch_sessions(monkeypatch, engine, gpu_svc_mod, serve_svc_mod)
    _patch_gpu_inventory(monkeypatch, rows=[{"id": "gpu-live"}])
    await _add_gpu_listing(engine, "gpu-stale", miner_id="shop", status="active")

    svc = ServeService()
    with pytest.raises(UnknownGpuError):
        await svc.submit_compute_request("gpu-stale", "m", {})
    with pytest.raises(UnknownGpuError):
        await svc.submit_compute_request("gpu-catalog", "m", {})
    ok = await svc.submit_compute_request("gpu-live", "m", {})
    assert ok["success"] is True


@pytest.mark.asyncio
async def test_submit_rejects_empty_gpu_id(monkeypatch, engine):
    _patch_sessions(monkeypatch, engine, gpu_svc_mod, serve_svc_mod)
    _patch_gpu_inventory(monkeypatch, rows=[{"id": "gpu-live"}])
    svc = ServeService()
    with pytest.raises(UnknownGpuError):
        await svc.submit_compute_request("   ", "m", {})


@pytest.mark.asyncio
async def test_submit_rejects_when_no_inventory_verifies_gpu(monkeypatch, engine):
    """Successful empty live inventory is authoritative; the unscoped catalog is not."""
    _patch_sessions(monkeypatch, engine, gpu_svc_mod, serve_svc_mod)
    _patch_gpu_inventory(monkeypatch, rows=[])
    svc = ServeService()
    with pytest.raises(UnknownGpuError):
        await svc.submit_compute_request("gpu-anything", "m", {})
    with pytest.raises(UnknownGpuError):
        await svc.submit_compute_request("gpu-catalog", "m", {})


# --- queue ordering and bound --------------------------------------------------


@pytest.mark.asyncio
async def test_worker_processes_highest_priority_first(monkeypatch, engine):
    _patch_sessions(monkeypatch, engine, worker_mod)
    base = datetime.now(UTC)
    # urgent submitted LAST must still run FIRST
    for i, (rid, prio) in enumerate((("r-low", "low"), ("r-normal", "normal"), ("r-high", "high"), ("r-urgent", "urgent"))):
        await _add_request(engine, rid, prio, base + timedelta(seconds=i))

    processed: list[str] = []

    async def fake_execute(request_id: str) -> None:
        processed.append(request_id)

    monkeypatch.setattr(worker_mod, "_execute_and_store", fake_execute)
    count = await process_queued_requests()
    assert count == 4
    assert processed == ["r-urgent", "r-high", "r-normal", "r-low"]


@pytest.mark.asyncio
async def test_worker_queue_read_is_bounded(monkeypatch, engine):
    _patch_sessions(monkeypatch, engine, worker_mod)
    base = datetime.now(UTC)
    for i in range(3):
        await _add_request(engine, f"r{i}", "normal", base + timedelta(seconds=i))

    processed: list[str] = []

    async def fake_execute(request_id: str) -> None:
        processed.append(request_id)

    monkeypatch.setattr(worker_mod, "_execute_and_store", fake_execute)
    try:
        monkeypatch.setattr(worker_mod.settings, "edge_worker_batch_size", 2)
    except (AttributeError, ValueError):
        pass  # pre-fix Settings has no such field; the unbounded read fails the assert below
    count = await process_queued_requests()
    # Only the batch-size prefix of the queue is touched this poll; the
    # fake executor does not flip statuses, so all three rows stay queued.
    assert count == 2
    assert processed == ["r0", "r1"]
