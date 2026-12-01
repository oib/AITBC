"""#3720: GET /v1/transactions must honor its filters and bound the scan.

Before the fix the route accepted ``transaction_type`` and ``action`` but
ignored both, loaded every ``gpu_registry`` row with no limit, filtered
``status``/``island_id`` in Python, and reported every row as action
``'offer'``.
"""

from __future__ import annotations

import asyncio
import sys
import uuid
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

import gpu_service.main as main  # noqa: E402
from gpu_service.domain.gpu_market import GPURegistry  # noqa: E402
from gpu_service.main import app  # noqa: E402
from gpu_service.storage import get_session  # noqa: E402


@pytest.fixture
def client():
    app.dependency_overrides[main.require_gpu_api_key] = lambda: {"role": "gpu_admin"}
    with TestClient(app) as c:
        yield c
    app.dependency_overrides.clear()


async def _seed(miner_id: str, status: str = "available", model: str = "TestGPU") -> str:
    gpu_id = f"gpu_tx_{uuid.uuid4().hex[:10]}"
    async with get_session() as session:
        session.add(GPURegistry(id=gpu_id, miner_id=miner_id, model=model, status=status))
        await session.commit()
    return gpu_id


def test_status_filter_applies(client) -> None:
    miner = f"miner_tx_{uuid.uuid4().hex[:8]}"
    booked = asyncio.run(_seed(miner, status="booked"))
    asyncio.run(_seed(miner, status="offline"))

    resp = client.get("/v1/transactions", params={"status": "booked"})

    assert resp.status_code == 200, resp.text
    ids = [t["id"] for t in resp.json()]
    assert booked in ids
    assert all(t["status"] == "booked" for t in resp.json())


def test_island_id_filters_on_miner_id(client) -> None:
    miner_a = f"miner_tx_a_{uuid.uuid4().hex[:8]}"
    miner_b = f"miner_tx_b_{uuid.uuid4().hex[:8]}"
    mine = asyncio.run(_seed(miner_a))
    asyncio.run(_seed(miner_b))

    resp = client.get("/v1/transactions", params={"island_id": miner_a})

    assert resp.status_code == 200, resp.text
    ids = [t["id"] for t in resp.json()]
    assert mine in ids
    assert all(t["miner_id"] == miner_a for t in resp.json())


def test_transaction_type_is_honored(client) -> None:
    asyncio.run(_seed(f"miner_tx_{uuid.uuid4().hex[:8]}"))

    ok = client.get("/v1/transactions", params={"transaction_type": "gpu_market"})
    assert ok.status_code == 200, ok.text

    bad = client.get("/v1/transactions", params={"transaction_type": "escrow"})
    assert bad.status_code == 400, bad.text


def test_action_filter_is_honored(client) -> None:
    asyncio.run(_seed(f"miner_tx_{uuid.uuid4().hex[:8]}"))

    offers = client.get("/v1/transactions", params={"action": "offer"})
    assert offers.status_code == 200, offers.text
    assert len(offers.json()) >= 1

    # The registry only stores offers — any other action matches nothing.
    other = client.get("/v1/transactions", params={"action": "booking"})
    assert other.status_code == 200, other.text
    assert other.json() == []


def test_limit_bounds_the_result(client) -> None:
    miner = f"miner_tx_{uuid.uuid4().hex[:8]}"
    for _ in range(3):
        asyncio.run(_seed(miner))

    resp = client.get("/v1/transactions", params={"island_id": miner, "limit": 2})

    assert resp.status_code == 200, resp.text
    assert len(resp.json()) == 2

    too_big = client.get("/v1/transactions", params={"limit": 1001})
    assert too_big.status_code == 422
    too_small = client.get("/v1/transactions", params={"limit": 0})
    assert too_small.status_code == 422
