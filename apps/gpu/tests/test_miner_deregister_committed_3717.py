"""#3717: DELETE /v1/miners/{id} must not silently end live reservations.

Before the fix the endpoint set *every* GPU of the miner to 'deregistered'
— booked and in_use rows included — with no FSM check, while the OfferFSM
forbids RESERVED → DELISTED and the #1388 liveness paths protect committed
rows. The endpoint now answers 409 while any GPU is booked/in_use and only
deregisters fully-uncommitted miners.
"""

from __future__ import annotations

import asyncio
import sys
import uuid
from decimal import Decimal
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

import gpu_service.main as main  # noqa: E402
from gpu_service.domain.gpu_market import GPURegistry  # noqa: E402
from gpu_service.main import app  # noqa: E402
from gpu_service.storage import get_session  # noqa: E402


async def _seed_miner(miner_id: str, statuses: list[str]) -> dict[str, str]:
    rows: dict[str, str] = {}
    async with get_session() as session:
        for status in statuses:
            gpu_id = f"gpu_3717_{uuid.uuid4().hex[:8]}"
            session.add(
                GPURegistry(
                    id=gpu_id,
                    miner_id=miner_id,
                    model="TestGPU",
                    status=status,
                    price_per_hour=Decimal("1.5"),
                )
            )
            rows[gpu_id] = status
        await session.commit()
    return rows


async def _statuses(gpu_ids: list[str]) -> dict[str, str]:
    async with get_session() as session:
        result = await session.execute(select(GPURegistry).where(GPURegistry.id.in_(gpu_ids)))
        return {gpu.id: gpu.status for gpu in result.scalars().all()}


@pytest.fixture
def client():
    app.dependency_overrides[main.require_gpu_api_key] = lambda: {"role": "gpu_admin"}
    with TestClient(app) as c:
        yield c
    app.dependency_overrides.clear()


def test_booked_gpu_blocks_deregister(client) -> None:
    miner_id = f"miner_3717_{uuid.uuid4().hex[:8]}"
    rows = asyncio.run(_seed_miner(miner_id, ["available", "booked"]))
    resp = client.delete(f"/v1/miners/{miner_id}")
    assert resp.status_code == 409, resp.text
    after = asyncio.run(_statuses(list(rows)))
    # whole-op refusal: committed row stays booked, sibling stays available
    assert set(after.values()) == {"available", "booked"}


def test_in_use_gpu_blocks_deregister(client) -> None:
    miner_id = f"miner_3717_{uuid.uuid4().hex[:8]}"
    rows = asyncio.run(_seed_miner(miner_id, ["in_use"]))
    resp = client.delete(f"/v1/miners/{miner_id}")
    assert resp.status_code == 409, resp.text
    after = asyncio.run(_statuses(list(rows)))
    assert set(after.values()) == {"in_use"}


def test_uncommitted_miner_deregisters(client) -> None:
    miner_id = f"miner_3717_{uuid.uuid4().hex[:8]}"
    rows = asyncio.run(_seed_miner(miner_id, ["available", "offline", "online", "deregistered"]))
    resp = client.delete(f"/v1/miners/{miner_id}")
    assert resp.status_code == 200, resp.text
    after = asyncio.run(_statuses(list(rows)))
    assert set(after.values()) == {"deregistered"}


def test_miner_without_gpus_still_ok(client) -> None:
    resp = client.delete(f"/v1/miners/miner_3717_none_{uuid.uuid4().hex[:8]}")
    assert resp.status_code == 200, resp.text
