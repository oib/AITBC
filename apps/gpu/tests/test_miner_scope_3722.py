"""Pins for #3722: hardware_uuid/gpu_id matches are scoped to the owning miner.

Before this change ``POST /v1/gpu/register`` and the edge-gpu scan matched an
existing row by ``hardware_uuid`` regardless of ``miner_id`` — miner B's
registration rewrote miner A's row specs while the reply named miner B, and
a scan for miner C listed miner A's row as C's GPU.
"""

from __future__ import annotations

import uuid

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import AsyncSession

from gpu_service import main
from gpu_service.domain.gpu_market import GPURegistry
from gpu_service.services.edge_gpu_service import EdgeGPUService
from gpu_service.storage import engine


@pytest.fixture
def client():
    app = main.app
    app.dependency_overrides[main.require_gpu_api_key] = lambda: {"role": "gpu_admin"}
    with TestClient(app) as c:
        yield c
    app.dependency_overrides.clear()


def _ids() -> tuple[str, str]:
    return f"m-{uuid.uuid4().hex[:6]}", f"gpu-{uuid.uuid4().hex[:6]}"


def test_register_cross_miner_hardware_uuid_409(client) -> None:
    miner_a, _ = _ids()
    hw = f"uuid-{uuid.uuid4().hex[:8]}"
    # Miner A registers the hardware first.
    resp_a = client.post(
        "/v1/gpu/register",
        json={
            "gpu_id": f"gpu-a-{uuid.uuid4().hex[:6]}",
            "miner_id": miner_a,
            "specs": {"model": "A100", "memory_gb": 80, "uuid": hw},
        },
    )
    assert resp_a.status_code == 200, resp_a.text

    # Miner B tries to claim the same hardware_uuid.
    resp_b = client.post(
        "/v1/gpu/register",
        json={
            "gpu_id": f"gpu-b-{uuid.uuid4().hex[:6]}",
            "miner_id": f"m-{uuid.uuid4().hex[:6]}",
            "specs": {"model": "H100", "memory_gb": 96, "uuid": hw},
        },
    )
    assert resp_b.status_code == 409, resp_b.text
    assert resp_b.json()["owner_miner_id"] == miner_a


def test_register_cross_miner_gpu_id_409(client) -> None:
    gpu_id = f"gpu-{uuid.uuid4().hex[:6]}"
    miner_a = f"m-{uuid.uuid4().hex[:6]}"
    resp_a = client.post("/v1/gpu/register", json={"gpu_id": gpu_id, "miner_id": miner_a, "specs": {}})
    assert resp_a.status_code == 200, resp_a.text

    resp_b = client.post(
        "/v1/gpu/register",
        json={"gpu_id": gpu_id, "miner_id": f"m-{uuid.uuid4().hex[:6]}", "specs": {"model": "EVIL"}},
    )
    assert resp_b.status_code == 409, resp_b.text
    assert resp_b.json()["owner_miner_id"] == miner_a


def test_register_same_miner_reregisters(client) -> None:
    miner = f"m-{uuid.uuid4().hex[:6]}"
    hw = f"uuid-{uuid.uuid4().hex[:8]}"
    gpu_id = f"gpu-{uuid.uuid4().hex[:6]}"
    for _ in range(2):
        resp = client.post(
            "/v1/gpu/register",
            json={"gpu_id": gpu_id, "miner_id": miner, "specs": {"model": "A100", "uuid": hw}},
        )
        assert resp.status_code == 200, resp.text
    assert resp.json()["miner_id"] == miner


@pytest.mark.asyncio
async def test_edge_scan_skips_foreign_hardware_uuid(monkeypatch) -> None:
    miner_a = f"miner-a-{uuid.uuid4().hex[:6]}"
    miner_b = f"miner-b-{uuid.uuid4().hex[:6]}"
    hw = f"uuid-{uuid.uuid4().hex[:8]}"
    gpu_id = f"gpu_{miner_a}_0"

    async with AsyncSession(engine, expire_on_commit=False) as session:
        session.add(
            GPURegistry(
                id=gpu_id,
                miner_id=miner_a,
                model="A100",
                memory_gb=80,
                hardware_uuid=hw,
                status="available",
            )
        )
        await session.commit()

        svc = EdgeGPUService(session)
        monkeypatch.setattr(
            svc,
            "_discover_gpus_via_nvidia_smi",
            lambda: [{"uuid": hw, "index": 0, "name": "H100", "memory_mb": 98304, "cuda_version": "12.0"}],
        )
        out = await svc.discover_and_register_edge_gpus(miner_b)

        assert out["registered"] == 0
        assert out["gpus"] == []

        # Miner A's row was not rewritten.
        from sqlmodel import select

        row = (await session.execute(select(GPURegistry).where(GPURegistry.id == gpu_id))).scalar_one()
        assert row.miner_id == miner_a
        assert row.model == "A100"
