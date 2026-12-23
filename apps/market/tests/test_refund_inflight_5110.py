"""Pins for #5110 market side: an inflight refund is a 202, not a 400.

The release route has answered the admitted-but-unsealed shape with 202
since #4491; the refund route raises ValueError 'Escrow refund failed'
which the endpoint maps to a 400 — a wrong answer for a normal refund
waiting on its 60 s block. The refund path must mirror the release path:
raise EscrowRefundInflight, answer 202 with the payload, mark nothing.
"""

import sys
from collections.abc import AsyncIterator
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

from market_service.domain.market import MarketJob, MarketJobPayment
from market_service.services.market_service import MarketService
from market_service.storage import get_session_context


@pytest.fixture
async def session() -> AsyncIterator[AsyncSession]:
    async with get_session_context() as s:
        yield s


async def _refundable_job(session: AsyncSession, jid: str) -> str:
    pay = MarketJobPayment(job_id=jid, amount=10, status="escrowed")
    job = MarketJob(
        id=jid,
        state="FAILED",
        escrow_contract_id="esc-1",
        payment_id=pay.id,
        payment_status="escrowed",
    )
    session.add_all([pay, job])
    # commit, not flush: the service under test rolls back on the inflight
    # path, and a flush-only fixture would vanish with it.
    await session.commit()
    return jid


INFLIGHT_ANSWER = {
    "success": False,
    "inflight": True,
    "refund_tx_hash": "0xinflightrefund",
    "settlement_status": "inflight",
    "message": "escrow refund leg submitted and admitted; settlement pending seal",
}


class TestInflightRefund:
    @pytest.mark.asyncio
    async def test_inflight_raises_and_marks_nothing(self, session):
        """ATTACK: an inflight chain answer must raise EscrowRefundInflight (the endpoint maps
        it to 202) — never the ValueError that becomes a 400 'failed'."""
        jid = await _refundable_job(session, "job-refund-inflight-1")
        svc = MarketService(session)
        svc._rpc_client.refund_escrow = AsyncMock(return_value=dict(INFLIGHT_ANSWER))
        from market_service.services.market_service.job_settlement import EscrowRefundInflight

        with pytest.raises(EscrowRefundInflight) as exc_info:
            await svc.refund_market_job_payment(jid)
        assert exc_info.value.payload["refund_tx_hash"] == "0xinflightrefund"
        assert exc_info.value.job_id == jid
        # the job row must be untouched: no REFUNDED write on an unsealed leg
        job = await session.get(MarketJob, jid)
        assert job is not None and job.state == "FAILED"
        payment = await session.get(MarketJobPayment, job.payment_id)
        assert payment is not None and payment.status == "escrowed"
        svc._rpc_client.refund_escrow.assert_called_once()

    @pytest.mark.asyncio
    async def test_sealed_refund_does_not_raise_inflight(self, session):
        """CONTROL: a verified settle takes the normal refund path."""
        jid = await _refundable_job(session, "job-refund-sealed-1")
        svc = MarketService(session)
        svc._rpc_client.refund_escrow = AsyncMock(
            return_value={"success": True, "refund_tx_hash": "0xsealedrefund", "refunded_amount": "10"}
        )
        result = await svc.refund_market_job_payment(jid)
        assert result is not None
        job = await session.get(MarketJob, jid)
        assert job is not None and job.state == "REFUNDED"
        svc._rpc_client.refund_escrow.assert_called_once()

    @pytest.mark.asyncio
    async def test_definitive_refusal_still_raises_valueerror(self, session):
        """CONTROL: a definitive chain refusal (not inflight) stays a ValueError — a real failure."""
        jid = await _refundable_job(session, "job-refund-refused-1")
        svc = MarketService(session)
        svc._rpc_client.refund_escrow = AsyncMock(return_value={"success": False, "error": "escrow expired"})
        with pytest.raises(ValueError):
            await svc.refund_market_job_payment(jid)
