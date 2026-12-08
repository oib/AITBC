"""Pin for #4491 market-side: an inflight chain answer is a defer, not a failure.

release_market_job_payment must raise EscrowReleaseInflight (mapping to 202
at the endpoint) when the chain admits the release leg but it has not
sealed — the job must stay COMPLETED/escrowed, never error out as a failed
release and never mark RELEASED on an unsealed leg.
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
from market_service.services.market_service.job_settlement import EscrowReleaseInflight
from market_service.storage import get_session_context


@pytest.fixture
async def session() -> AsyncIterator[AsyncSession]:
    async with get_session_context() as s:
        yield s


async def _job(session: AsyncSession, jid: str) -> str:
    pay = MarketJobPayment(job_id=jid, amount=10, status="escrowed")
    job = MarketJob(
        id=jid,
        state="COMPLETED",
        escrow_contract_id="esc-1",
        payment_id=pay.id,
        payment_status="escrowed",
    )
    session.add_all([pay, job])
    # commit, not flush: the service under test rolls back its own settle
    # attempt on the inflight path, and a flush-only fixture would vanish
    # with it (the rollback discards everything uncommitted in the session).
    await session.commit()
    return jid


class TestInflightRelease:
    @pytest.mark.asyncio
    async def test_inflight_raises_and_marks_nothing(self, session):
        jid = await _job(session, "job-inflight-1")
        svc = MarketService(session)
        svc._rpc_client.release_escrow = AsyncMock(
            return_value={
                "success": False,
                "inflight": True,
                "tx_hash": "0xinflight",
                "settlement_status": "inflight",
                "message": "escrow release leg submitted and admitted; settlement pending seal",
            }
        )
        with pytest.raises(EscrowReleaseInflight) as exc_info:
            await svc.release_market_job_payment(jid)
        assert exc_info.value.payload["tx_hash"] == "0xinflight"
        assert exc_info.value.job_id == jid
        # the job row must be untouched: no RELEASED write, payment still held
        job = await session.get(MarketJob, jid)
        assert job is not None and job.state == "COMPLETED"
        payment = await session.get(MarketJobPayment, job.payment_id)
        assert payment is not None and payment.status == "escrowed"
        svc._rpc_client.release_escrow.assert_called_once()

    @pytest.mark.asyncio
    async def test_success_does_not_raise_inflight(self, session):
        jid = await _job(session, "job-success-1")
        svc = MarketService(session)
        svc._rpc_client.release_escrow = AsyncMock(return_value={"success": True, "tx_hash": "0xsealed"})
        result = await svc.release_market_job_payment(jid)
        assert result is not None
        svc._rpc_client.release_escrow.assert_called_once()
