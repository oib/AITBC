"""#3718: the gpu_market offer path must upsert the local mirror, never reset it.

Before the fix the signed GPU_REGISTER was admitted on-chain first, then a
plain ``session.add`` hit the primary key on any existing gpu_id — the caller
got a bare 500 and the blockchain_tx_hash was lost. A same-owner re-offer must
refresh the mirror row in place; a foreign owner or a committed/terminal row
(booked/in_use/deregistered) is refused with 409 *before* the chain spend so a
re-offer can never silently un-book capacity; and a post-admission mirror
failure still returns the tx hash.
"""

from __future__ import annotations

import asyncio
import sys
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

import gpu_service.main as main  # noqa: E402
from gpu_service.domain.gpu_market import GPURegistry  # noqa: E402
from gpu_service.main import app  # noqa: E402
from gpu_service.storage import get_session  # noqa: E402

CHAIN = "bc-2"
TX_HASH = "0xdeadbeef123"


def _signed_tx(gpu_id: str, **payload_overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "gpu_id": gpu_id,
        "miner_id": "miner-1",
        "model": "A100",
        "memory_gb": 80,
        "price_per_hour": "1.5",
        "region": "eu-central",
        "capabilities": ["fp16"],
    }
    payload.update(payload_overrides)
    return {
        "from": "0xProviderWallet",
        "to": "0xProviderWallet",
        "amount": 0,
        "fee": 360000,
        "nonce": 7,
        "type": "GPU_REGISTER",
        "chain_id": CHAIN,
        "payload": payload,
        "signature": "ab" * 65,
    }


async def _seed_gpu(gpu_id: str, miner_id: str, status: str, **over: Any) -> None:
    """Insert a GPURegistry row directly — bypasses the offer path."""
    fields: dict[str, Any] = {
        "id": gpu_id,
        "miner_id": miner_id,
        "model": "SeedModel",
        "memory_gb": 40,
        "price_per_hour": Decimal("1.5"),
        "status": status,
        "region": "seed-region",
        "capabilities": [],
        "chain_id": CHAIN,
    }
    fields.update(over)
    async with get_session() as session:
        session.add(GPURegistry(**fields))
        await session.commit()


async def _registry_row(gpu_id: str) -> dict[str, Any] | None:
    from sqlalchemy import select

    async with get_session() as session:
        row = (await session.execute(select(GPURegistry).where(GPURegistry.id == gpu_id))).scalars().first()
        return (
            None
            if row is None
            else {
                "status": row.status,
                "price_per_hour": str(row.price_per_hour),
                "miner_id": row.miner_id,
                "model": row.model,
                "memory_gb": row.memory_gb,
                "region": row.region,
                "capabilities": row.capabilities,
                "chain_id": row.chain_id,
                "average_rating": row.average_rating,
                "total_reviews": row.total_reviews,
                "hardware_uuid": row.hardware_uuid,
                "cuda_version": row.cuda_version,
            }
        )


async def _gpu_count(gpu_id: str) -> int:
    from sqlalchemy import func, select

    async with get_session() as session:
        result = await session.execute(select(func.count()).select_from(GPURegistry).where(GPURegistry.id == gpu_id))
        return int(result.scalar_one())


def _registry_row_sync(gpu_id: str) -> dict[str, Any] | None:
    return asyncio.run(_registry_row(gpu_id))


def _gpu_count_sync(gpu_id: str) -> int:
    return asyncio.run(_gpu_count(gpu_id))


@pytest.fixture
def client(monkeypatch):
    calls: list[dict] = []

    async def fake_submit(tx: dict[str, Any]) -> dict[str, Any]:
        calls.append(tx)
        return {"transaction_hash": TX_HASH}

    monkeypatch.setattr(main._rpc_client, "submit_transaction", fake_submit)
    app.dependency_overrides[main.require_gpu_api_key] = lambda: {"role": "gpu_admin"}
    with TestClient(app) as c:
        c.calls = calls  # type: ignore[attr-defined]
        yield c
    app.dependency_overrides.clear()


def _post(client, gpu_id: str, tx: dict[str, Any] | None = None):
    body: dict[str, Any] = {"type": "gpu_market", "action": "offer", "tx": tx if tx is not None else _signed_tx(gpu_id)}
    return client.post("/v1/transactions", json=body)


def test_foreign_owner_reoffer_is_409_before_chain_spend(client):
    """A gpu_id owned by a different miner is a conflict — refused before the
    on-chain GPU_REGISTER spend, and the existing row is untouched."""
    gpu_id = "gpu_3718_foreign"
    asyncio.run(_seed_gpu(gpu_id, "miner-1", "available", price_per_hour=Decimal("3.25"), model="SeedModel"))
    resp = _post(client, gpu_id, tx=_signed_tx(gpu_id, miner_id="miner-2", price_per_hour="9.99", model="H100"))
    assert resp.status_code == 409, resp.text
    assert client.calls == [], "foreign-owner conflict must not spend an on-chain GPU_REGISTER"
    row = _registry_row_sync(gpu_id)
    assert row is not None
    assert row["miner_id"] == "miner-1"
    assert row["status"] == "available"
    assert Decimal(row["price_per_hour"]) == Decimal("3.25")
    assert row["model"] == "SeedModel"


def test_same_owner_reoffer_on_available_upserts(client):
    """Same-owner re-offer on an uncommitted row refreshes the offer-declared
    fields in place — one row, new price/model, tx hash in the response."""
    gpu_id = "gpu_3718_same_available"
    asyncio.run(_seed_gpu(gpu_id, "miner-1", "available"))
    resp = _post(client, gpu_id, tx=_signed_tx(gpu_id, price_per_hour="2.5", model="H100", memory_gb=96))
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["status"] == "success"
    assert data["transaction_id"] == gpu_id
    assert data["blockchain_registered"] is True
    assert data["blockchain_tx_hash"] == TX_HASH
    row = _registry_row_sync(gpu_id)
    assert row is not None
    assert row["status"] == "available"
    assert Decimal(row["price_per_hour"]) == Decimal("2.5")
    assert row["model"] == "H100"
    assert row["memory_gb"] == 96
    assert row["miner_id"] == "miner-1"
    assert row["capabilities"] == ["fp16"]
    assert row["region"] == "eu-central"
    assert _gpu_count_sync(gpu_id) == 1, "upsert must not duplicate the row"
    assert len(client.calls) == 1


def test_same_owner_reoffer_on_offline_canonicalizes_available(client):
    """'offline' is uncommitted liveness state — a same-owner re-offer is
    admitted and the mirror canonicalizes back to 'available'."""
    gpu_id = "gpu_3718_same_offline"
    asyncio.run(_seed_gpu(gpu_id, "miner-1", "offline", model="OldModel", price_per_hour=Decimal("1.0")))
    resp = _post(client, gpu_id, tx=_signed_tx(gpu_id, model="A100", price_per_hour="4.0"))
    assert resp.status_code == 200, resp.text
    row = _registry_row_sync(gpu_id)
    assert row is not None
    assert row["status"] == "available"
    assert row["model"] == "A100"
    assert Decimal(row["price_per_hour"]) == Decimal("4.0")
    assert len(client.calls) == 1


@pytest.mark.parametrize("committed_status", ["booked", "in_use", "deregistered"])
def test_same_owner_reoffer_on_committed_status_is_409(client, committed_status):
    """booked/in_use/deregistered rows are committed or terminal — a re-offer
    must be refused BEFORE chain submission and leave the row untouched."""
    gpu_id = f"gpu_3718_committed_{committed_status}"
    asyncio.run(
        _seed_gpu(
            gpu_id,
            "miner-1",
            committed_status,
            price_per_hour=Decimal("1.5"),
            model="BookedModel",
        )
    )
    resp = _post(client, gpu_id, tx=_signed_tx(gpu_id, price_per_hour="2.5", model="H100"))
    assert resp.status_code == 409, resp.text
    assert "committed or terminal" in resp.text
    assert client.calls == [], "committed/terminal row must not spend an on-chain GPU_REGISTER"
    row = _registry_row_sync(gpu_id)
    assert row is not None
    assert row["status"] == committed_status
    assert Decimal(row["price_per_hour"]) == Decimal("1.5")
    assert row["model"] == "BookedModel"


def test_upsert_preserves_reputation_and_identity_fields(client):
    """The upsert refreshes offer-declared fields only — reputation, the
    physical hardware_uuid and cuda_version are not offer-declared and must
    survive a same-owner re-offer."""
    gpu_id = "gpu_3718_reputation"
    asyncio.run(
        _seed_gpu(
            gpu_id,
            "miner-1",
            "available",
            average_rating=4.5,
            total_reviews=7,
            hardware_uuid="uuid-x",
            cuda_version="12.1",
        )
    )
    resp = _post(client, gpu_id, tx=_signed_tx(gpu_id, model="H100", price_per_hour="2.5"))
    assert resp.status_code == 200, resp.text
    row = _registry_row_sync(gpu_id)
    assert row is not None
    # offer-declared fields refreshed
    assert row["model"] == "H100"
    assert Decimal(row["price_per_hour"]) == Decimal("2.5")
    assert row["status"] == "available"
    # preserved fields untouched
    assert row["average_rating"] == 4.5
    assert row["total_reviews"] == 7
    assert row["hardware_uuid"] == "uuid-x"
    assert row["cuda_version"] == "12.1"
    assert _gpu_count_sync(gpu_id) == 1


def test_mirror_commit_failure_returns_tx_hash(client, monkeypatch):
    """If the local mirror write fails AFTER the chain admitted the
    GPU_REGISTER, the 500 must still carry blockchain_tx_hash — the caller
    needs it to reconcile the missing mirror row."""
    from sqlalchemy.ext.asyncio import AsyncSession

    async def boom(self: AsyncSession) -> None:
        raise RuntimeError("mirror write failed")

    monkeypatch.setattr(AsyncSession, "commit", boom)
    gpu_id = "gpu_3718_mirror_fail"
    resp = _post(client, gpu_id)
    assert resp.status_code == 500, resp.text
    assert resp.json()["blockchain_tx_hash"] == TX_HASH
    assert _registry_row_sync(gpu_id) is None, "rolled-back mirror write must not persist a row"
