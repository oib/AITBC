"""Pins for AUDIT-AI-LIST-TOTAL-AND-DROPPED-CURRENCY-1 (#3758).

GET /jobs reported ``total`` as the size of the returned page
(limit=2 over 3 jobs gave total=2), and POST /jobs accepted
``payment_currency`` but neither stored nor returned it — the amount was
kept without the currency it was quoted in.
"""

from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

import pytest

_DB_DIR = Path(tempfile.mkdtemp(prefix="aitbc_ai_listcur_test_"))
os.environ.setdefault("AI_SERVICE_DATABASE_URL", f"sqlite+aiosqlite:///{_DB_DIR / 'ai_listcur.db'}")
os.environ["AITBC_AI_CLIENT_KEYS"] = "test-key-a:tenant-a,test-key-b:tenant-b"
os.environ["AITBC_AI_EXECUTE_JOBS"] = "false"
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "examples" / "src"))

from sqlmodel import SQLModel  # noqa: E402

from aitbc_ai.main import app  # noqa: E402
from aitbc_ai.storage import engine  # noqa: E402


@pytest.fixture
async def client():
    from httpx import ASGITransport, AsyncClient

    os.environ["AITBC_AI_EXECUTE_JOBS"] = "false"

    async with engine.begin() as conn:
        await conn.run_sync(SQLModel.metadata.drop_all)
        await conn.run_sync(SQLModel.metadata.create_all)
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test", headers={"Authorization": "Bearer test-key-a"}) as c:
        yield c


async def _submit(client, **overrides):
    body = {"task_type": "inference", "task_data": {"prompt": "hi"}}
    body.update(overrides)
    resp = await client.post("/jobs", json=body)
    assert resp.status_code == 201, resp.text
    return resp.json()


@pytest.mark.asyncio
async def test_total_is_full_match_count_not_page_size(client) -> None:
    for _ in range(3):
        await _submit(client)
    resp = await client.get("/jobs", params={"limit": 2})
    assert resp.status_code == 200
    data = resp.json()
    assert len(data["jobs"]) == 2
    assert data["total"] == 3


@pytest.mark.asyncio
async def test_total_respects_state_filter(client) -> None:
    for _ in range(2):
        await _submit(client)
    resp = await client.get("/jobs", params={"limit": 1, "state": "pending"})
    data = resp.json()
    assert len(data["jobs"]) == 1
    assert data["total"] == 2
    resp = await client.get("/jobs", params={"state": "completed"})
    assert resp.json()["total"] == 0


@pytest.mark.asyncio
async def test_payment_currency_stored_and_returned(client) -> None:
    job = await _submit(client, payment_amount=1.5, payment_currency="USD")
    assert job["payment_currency"] == "USD"
    assert job["payment_amount"] == 1.5

    got = await client.get(f"/jobs/{job['id']}")
    assert got.status_code == 200
    assert got.json()["payment_currency"] == "USD"

    listing = await client.get("/jobs")
    assert listing.json()["jobs"][0]["payment_currency"] == "USD"


@pytest.mark.asyncio
async def test_payment_currency_defaults_to_aitbc_token(client) -> None:
    job = await _submit(client)
    assert job["payment_currency"] == "aitbc_token"
