"""#3715: PUT /v1/gpu/{gpu_id} must refuse status strings outside the
GPURegistry→OfferStatus map, and must not treat an unknown *current*
status as AVAILABLE.

Before the fix, ``_validate_gpu_status_transition`` passed unknown new
statuses through verbatim (``"bogus"``, ``"reserved"`` got stored) and
defaulted an unknown current status to AVAILABLE — so a poisoned or
deregistered-adjacent row could walk back to booked/available, undoing
the #2904 terminal delist.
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


async def _seed_gpu(status: str) -> str:
    gpu_id = f"gpu_3715_{uuid.uuid4().hex[:8]}"
    async with get_session() as session:
        session.add(
            GPURegistry(
                id=gpu_id,
                miner_id="miner_3715",
                model="TestGPU",
                status=status,
                price_per_hour=Decimal("1.5"),
            )
        )
        await session.commit()
    return gpu_id


async def _status(gpu_id: str) -> str:
    async with get_session() as session:
        result = await session.execute(select(GPURegistry).where(GPURegistry.id == gpu_id))
        return result.scalar_one().status


@pytest.fixture
def client():
    app.dependency_overrides[main.require_gpu_api_key] = lambda: {"role": "gpu_admin"}
    with TestClient(app) as c:
        yield c
    app.dependency_overrides.clear()


def test_unknown_new_status_rejected(client) -> None:
    gpu_id = asyncio.run(_seed_gpu("available"))
    resp = client.put(f"/v1/gpu/{gpu_id}", json={"status": "bogus"})
    assert resp.status_code == 400, resp.text
    assert asyncio.run(_status(gpu_id)) == "available"


def test_offer_spelling_reserved_rejected(client) -> None:
    """'reserved' is an OfferStatus, not a GPURegistry spelling — storing it
    verbatim used to poison the row."""
    gpu_id = asyncio.run(_seed_gpu("available"))
    resp = client.put(f"/v1/gpu/{gpu_id}", json={"status": "reserved"})
    assert resp.status_code == 400, resp.text
    assert asyncio.run(_status(gpu_id)) == "available"


def test_unknown_current_status_cannot_walk_back(client) -> None:
    """A row already carrying an unknown status must not be treated as
    AVAILABLE — that let a poisoned/deregistered GPU become booked again."""
    gpu_id = asyncio.run(_seed_gpu("bogus"))
    resp = client.put(f"/v1/gpu/{gpu_id}", json={"status": "booked"})
    assert resp.status_code == 400, resp.text
    assert asyncio.run(_status(gpu_id)) == "bogus"


def test_deregistered_stays_terminal(client) -> None:
    gpu_id = asyncio.run(_seed_gpu("deregistered"))
    resp = client.put(f"/v1/gpu/{gpu_id}", json={"status": "booked"})
    assert resp.status_code == 400, resp.text
    assert asyncio.run(_status(gpu_id)) == "deregistered"


def test_legit_transitions_still_work(client) -> None:
    gpu_id = asyncio.run(_seed_gpu("available"))
    assert client.put(f"/v1/gpu/{gpu_id}", json={"status": "booked"}).status_code == 200
    assert asyncio.run(_status(gpu_id)) == "booked"
    # booked → available is the FSM release edge
    assert client.put(f"/v1/gpu/{gpu_id}", json={"status": "available"}).status_code == 200
    assert asyncio.run(_status(gpu_id)) == "available"
