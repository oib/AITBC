"""#5182 pins: a dispute ruling without the right field name must not count
as a ruling for the provider.

Pre-fix the route reads ``resolve_data.get("resolution", "provider")`` — a
missing key, a wrong key name, or an empty body all silently adjudicate
for the provider, and a correction posted before the money moves is a
silent no-op answering 200. The operator hand-writes these requests; a
wrong field name is an easy mistake with money routing consequences.

Pin matrix (the audit's exact table):
- defect: ``{"outcome": "buyer"}`` — wrong key name — must be refused,
  not 200-pays-provider
- defect: ``{}`` — empty body — must be refused
- defect: ``provider`` then a correction to ``buyer`` while the payment
  is still escrowed — the second answer must not be a silent 200 no-op
- control: ``{"resolution": "buyer"}`` — 200, the payment flips to
  refund_pending (pays the buyer)
- control: ``{"resolution": "provider"}`` — 200, the payment stays
  escrowed for the release pass
- control: ``{"resolution": "refund"}`` — value validation still refuses
"""

from __future__ import annotations

import sys
from pathlib import Path
from uuid import uuid4

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

from market_service.domain.market import MarketJob
from market_service.storage import get_session_context

pytestmark = pytest.mark.asyncio


def _uid() -> str:
    return uuid4().hex[:8]


async def _seed_job() -> str:
    """A RUNNING job with an escrowed payment, ready to be disputed."""
    from decimal import Decimal

    from aitbc.crypto.crypto import derive_ethereum_address
    from market_service.domain.market import MarketJobPayment

    async with get_session_context() as session:
        job_id = f"job_r5182_{_uid()}"
        payment = MarketJobPayment(id=f"pay_{_uid()}", job_id=job_id, amount=Decimal("1.0"), status="escrowed")
        session.add(
            MarketJob(
                id=job_id,
                buyer_address=derive_ethereum_address("0x" + "11" * 32),
                provider_address=derive_ethereum_address("0x" + "22" * 32),
                service_type="ipfs",
                state="RUNNING",
                offer_id="offer_x",
                payload={},
                payment_id=payment.id,
            )
        )
        session.add(payment)
        await session.commit()
        return job_id


async def _dispute(client, job_id: str) -> None:
    r = client.post(f"/v1/market/jobs/{job_id}/dispute", json={"reason": "operator freeze"})
    assert r.status_code == 200, f"dispute setup failed: {r.status_code} {r.text[:200]}"


async def _payment_status(job_id: str) -> str | None:
    async with get_session_context() as session:
        job = await session.get(MarketJob, job_id)
        if job is None or not job.payment_id:
            return None
        from market_service.domain.market import MarketJobPayment

        payment = await session.get(MarketJobPayment, job.payment_id)
        return payment.status if payment else None


class TestWrongKeyRefused:
    async def test_outcome_key_is_refused_not_provider_ruling(self) -> None:
        """Defect pin — the audit's first bold row."""
        from fastapi.testclient import TestClient
        from market_service.main import app

        job_id = await _seed_job()
        with TestClient(app) as client:
            await _dispute(client, job_id)
            r = client.post(f"/v1/market/jobs/{job_id}/dispute/resolve", json={"outcome": "buyer"})
            assert r.status_code in (400, 422), f"a wrong key name silently ruled for the provider: {r.status_code}"

    async def test_empty_body_is_refused_not_provider_ruling(self) -> None:
        """Defect pin — the audit's second bold row."""
        from fastapi.testclient import TestClient
        from market_service.main import app

        job_id = await _seed_job()
        with TestClient(app) as client:
            await _dispute(client, job_id)
            r = client.post(f"/v1/market/jobs/{job_id}/dispute/resolve", json={})
            assert r.status_code in (400, 422), f"an empty body silently ruled for the provider: {r.status_code}"

    async def test_wrong_key_leaves_dispute_open(self) -> None:
        """Defect-shape pin: the refusal is a refusal — the freeze is not
        cleared, no adjudication happened, the operator can correct."""
        from fastapi.testclient import TestClient
        from market_service.main import app

        job_id = await _seed_job()
        with TestClient(app) as client:
            await _dispute(client, job_id)
            client.post(f"/v1/market/jobs/{job_id}/dispute/resolve", json={"outcome": "buyer"})
        async with get_session_context() as session:
            job = await session.get(MarketJob, job_id)
            assert job.dispute_cleared_at is None, "a refused ruling must not clear the freeze"


class TestCorrectionNotSilent:
    async def test_correction_after_provider_ruling_is_not_a_silent_noop(self) -> None:
        """Defect pin — the audit's third bold row: provider ruled, then
        corrected to buyer before the money moved. The second answer must
        not be a silent 200 that changes nothing."""
        from fastapi.testclient import TestClient
        from market_service.main import app

        job_id = await _seed_job()
        with TestClient(app) as client:
            await _dispute(client, job_id)
            r1 = client.post(f"/v1/market/jobs/{job_id}/dispute/resolve", json={"resolution": "provider"})
            assert r1.status_code == 200
            r2 = client.post(f"/v1/market/jobs/{job_id}/dispute/resolve", json={"resolution": "buyer"})
        assert r2.status_code == 409 or (await _payment_status(job_id)) == "refund_pending", (
            f"the correction was silently dropped: status {r2.status_code}, payment {await _payment_status(job_id)}"
        )


class TestResolutionControls:
    async def test_buyer_resolution_pays_buyer(self) -> None:
        """Control — the audit's first row."""
        from fastapi.testclient import TestClient
        from market_service.main import app

        job_id = await _seed_job()
        with TestClient(app) as client:
            await _dispute(client, job_id)
            r = client.post(f"/v1/market/jobs/{job_id}/dispute/resolve", json={"resolution": "buyer"})
            assert r.status_code == 200, f"buyer resolution broke: {r.status_code} {r.text[:200]}"
        assert (await _payment_status(job_id)) == "refund_pending"

    async def test_provider_resolution_keeps_escrow(self) -> None:
        """Control: a deliberate provider ruling still works exactly as before."""
        from fastapi.testclient import TestClient
        from market_service.main import app

        job_id = await _seed_job()
        with TestClient(app) as client:
            await _dispute(client, job_id)
            r = client.post(f"/v1/market/jobs/{job_id}/dispute/resolve", json={"resolution": "provider"})
            assert r.status_code == 200
        assert (await _payment_status(job_id)) == "escrowed"

    async def test_unknown_value_still_refused(self) -> None:
        """Control — the audit's second row: value validation unchanged."""
        from fastapi.testclient import TestClient
        from market_service.main import app

        job_id = await _seed_job()
        with TestClient(app) as client:
            await _dispute(client, job_id)
            r = client.post(f"/v1/market/jobs/{job_id}/dispute/resolve", json={"resolution": "refund"})
            assert r.status_code in (400, 404, 422), f"unknown resolution value not refused: {r.status_code}"
