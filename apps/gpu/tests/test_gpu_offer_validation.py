"""#1389: POST /v1/transactions offer path must validate status and price.

Before the fix, the gpu_market/offer branch wrote GPURegistry rows using
caller-controlled `status` (bypassing the OfferFSM validation PUT
/v1/gpu/{id} applies — arbitrary strings and unreserved 'booked'/'in_use'
states could be persisted) and an unvalidated `price_per_hour` (negative,
non-finite, or wider than the Numeric(20,8) column). Invalid offers are now
refused with 400 before any chain submission or local write.
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

import gpu_service.main as main  # noqa: E402
from gpu_service.main import app  # noqa: E402

CHAIN = "bc-2"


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


def _registry_row(gpu_id: str) -> dict[str, Any] | None:
    async def _run() -> dict[str, Any] | None:
        from sqlalchemy import select

        from gpu_service.domain.gpu_market import GPURegistry
        from gpu_service.storage import get_session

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
                }
            )

    return asyncio.run(_run())


@pytest.fixture
def client(monkeypatch):
    calls: list[dict] = []

    async def fake_submit(tx: dict[str, Any]) -> dict[str, Any]:
        calls.append(tx)
        return {"transaction_hash": "0xdeadbeef123"}

    monkeypatch.setattr(main._rpc_client, "submit_transaction", fake_submit)
    app.dependency_overrides[main.require_gpu_api_key] = lambda: {"role": "gpu_admin"}
    with TestClient(app) as c:
        c.calls = calls  # type: ignore[attr-defined]
        yield c
    app.dependency_overrides.clear()


def _post(client, gpu_id: str, tx: dict[str, Any] | None = None, **extra: Any):
    body: dict[str, Any] = {"type": "gpu_market", "action": "offer", "tx": tx if tx is not None else _signed_tx(gpu_id)}
    body.update(extra)
    return client.post("/v1/transactions", json=body)


def test_valid_offer_still_accepted(client):
    gpu_id = "gpu_offer_ok"
    resp = _post(client, gpu_id)
    assert resp.status_code == 200, resp.text
    row = _registry_row(gpu_id)
    assert row is not None
    assert row["status"] == "available"
    from decimal import Decimal

    assert Decimal(row["price_per_hour"]) == Decimal("1.5")
    assert client.calls == [_signed_tx(gpu_id)]


def test_unsigned_status_is_ignored(client):
    gpu_id = "gpu_offer_unsigned_status"
    resp = _post(client, gpu_id, status="booked")
    assert resp.status_code == 200, resp.text
    assert _registry_row(gpu_id)["status"] == "available"  # type: ignore[index]


@pytest.mark.parametrize("bad_status", ["booked", "in_use", "bogus", "offline"])
def test_non_available_status_rejected(client, bad_status):
    gpu_id = f"gpu_offer_st_{bad_status}"
    resp = _post(client, gpu_id, tx=_signed_tx(gpu_id, status=bad_status))
    assert resp.status_code == 400, resp.text
    assert _registry_row(gpu_id) is None
    assert client.calls == [], "invalid offer must be refused before chain submission"


def test_signed_payload_status_is_authoritative(client):
    """A signed payload claiming 'booked' is refused even if outer fields agree."""
    gpu_id = "gpu_offer_signed_booked"
    tx = _signed_tx(gpu_id, status="booked")
    resp = _post(client, gpu_id, tx=tx, status="booked")
    assert resp.status_code == 400, resp.text
    assert _registry_row(gpu_id) is None
    assert client.calls == []


@pytest.mark.parametrize("field", ["gpu_id", "miner_id"])
def test_required_offer_identity_must_be_signed(client, field):
    gpu_id = f"gpu_offer_unsigned_{field}"
    tx = _signed_tx(gpu_id)
    del tx["payload"][field]
    resp = _post(client, gpu_id, tx=tx, offer_id=gpu_id, provider_node_id="unsigned-miner")
    assert resp.status_code == 400, resp.text
    assert client.calls == []
    assert _registry_row(gpu_id) is None


def test_unsigned_hardware_is_not_mirrored(client):
    gpu_id = "gpu_offer_unsigned_fields"
    tx = _signed_tx(gpu_id)
    del tx["payload"]["region"]
    del tx["payload"]["capabilities"]
    resp = _post(
        client,
        gpu_id,
        tx=tx,
        offer_id=gpu_id,
        provider_node_id="unsigned-miner",
        specs={"model": "unsigned-model", "memory_gb": 1, "region": "unsigned-region", "capabilities": ["unsigned"]},
    )
    assert resp.status_code == 200, resp.text
    assert client.calls == [tx]
    row = _registry_row(gpu_id)
    assert row is not None
    assert row["miner_id"] == "miner-1"
    assert row["model"] == "A100"
    assert row["memory_gb"] == 80
    assert row["region"] == ""
    assert row["capabilities"] == []
    assert row["status"] == "available"


def test_non_registration_envelope_refused_before_relay(client):
    gpu_id = "gpu_offer_wrong_type"
    tx = _signed_tx(gpu_id)
    tx["type"] = "TRANSFER"
    resp = _post(client, gpu_id, tx=tx)
    assert resp.status_code == 400, resp.text
    assert client.calls == []
    assert _registry_row(gpu_id) is None


@pytest.mark.parametrize("bad_price", ["-5", "-0.00000001", "abc", "NaN", "Infinity", "1e30"])
def test_invalid_price_rejected(client, bad_price):
    gpu_id = f"gpu_offer_p_{abs(hash(bad_price)) % 100000}"
    tx = _signed_tx(gpu_id, price_per_hour=bad_price)
    resp = _post(client, gpu_id, tx=tx)
    assert resp.status_code == 400, resp.text
    assert _registry_row(gpu_id) is None
    assert client.calls == []


def test_zero_and_boundary_prices_accepted(client):
    for i, price in enumerate(["0", "0.00000001", "999999999999.99999999"]):
        gpu_id = f"gpu_offer_p_ok_{i}"
        resp = _post(client, gpu_id, tx=_signed_tx(gpu_id, price_per_hour=price))
        assert resp.status_code == 200, resp.text
        assert _registry_row(gpu_id) is not None


def test_missing_signed_price_rejected_despite_outer_price(client):
    """AUDIT-EDGE-GPU-OFFER-UNSIGNED-FALLBACK (#2805): an absent signed
    price_per_hour must not fall back to unsigned transaction_data —
    the on-chain offer is authoritative."""
    gpu_id = "gpu_offer_noprice"
    tx = _signed_tx(gpu_id)
    del tx["payload"]["price_per_hour"]
    resp = _post(client, gpu_id, tx=tx, price_per_gpu="9.99")
    assert resp.status_code == 400, resp.text
    assert _registry_row(gpu_id) is None
    assert client.calls == [], "invalid offer must be refused before chain submission"


def test_registry_id_comes_from_signed_payload_not_offer_id(client):
    """#2805: unsigned offer_id must not pick the GPURegistry primary key —
    a caller-chosen id could collide and 500, or shadow another listing."""
    gpu_id = "gpu_offer_signed_id"
    resp = _post(client, gpu_id, offer_id="attacker-chosen-id")
    assert resp.status_code == 200, resp.text
    assert _registry_row(gpu_id) is not None
    assert _registry_row("attacker-chosen-id") is None


def test_transport_failure_fails_closed_no_bookable_row(client, monkeypatch):
    """#2906: a transport-level chain failure must not mirror an 'available'
    GPURegistry row — the offer has no on-chain backing."""
    import httpx

    async def boom(tx: dict[str, Any]) -> dict[str, Any]:
        raise httpx.ConnectError("chain unreachable")

    monkeypatch.setattr(main._rpc_client, "submit_transaction", boom)
    gpu_id = "gpu_offer_transport"
    resp = _post(client, gpu_id)
    assert resp.status_code == 503, resp.text
    assert _registry_row(gpu_id) is None
