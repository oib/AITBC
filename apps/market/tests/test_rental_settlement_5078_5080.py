"""#5078/#5079/#5080 pins — the rental sweeper's settlement truth.

The auditor's trio, fixed together because giving the rental sweeper the
resolved escrow key alone would expose the other two on the default path:

- #5078: `_process_token` settles `token.escrow_contract_id or
  token.rental_id` — never `resolve_escrow_key(job)`. On the default
  `market host` path the escrow is keyed by the coordinator job id and the
  market job claims it in payload["escrow_job_id"], so the settle hits a
  404 forever: the buyer ends up refunded, the provider is never paid.
- #5079: the release decision reads the token alone — a dispute resolved
  for the buyer (payment refund_pending) still releases to the provider.
- #5080: the token flips to expired before the settle call, and coverage
  counts only active tokens — one failed release ends the exemption and
  the job sweeper refunds out from under the rental.
"""

from __future__ import annotations

import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncSession

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

from market_service.domain.market import IpfsRentalToken, MarketJob, MarketJobPayment
from market_service.services.ipfs_rental_sweeper import IpfsRentalSweeper
from market_service.services.market_job_sweeper import MarketJobSweeper
from market_service.services.market_service.shared import active_rental_token_covers
from market_service.storage import get_session_context

BUYER = "0xab0797Ae8cfF09B313c71cAb2f894B342b6e1d76"
PROVIDER = "0x241D3e44d42b6d4c270d0231780913f14386d90C"


class KeyedFakeRPC:
    """The auditor's fake-node shape: escrow rows exist under keys, and a
    settle against a key with no row fails the way the real node answers —
    so releasing the WRONG key is observably different from releasing the
    right one."""

    def __init__(self) -> None:
        self.escrow_rows: dict[str, dict] = {}
        self.tx_payloads: dict[str, dict] = {}
        self.released: list[str] = []
        self.refunded: list[str] = []
        self.fail_next_release = False

    async def release_escrow(self, job_id: str, body: dict | None = None) -> dict[str, Any] | None:
        if self.fail_next_release:
            self.fail_next_release = False
            raise ConnectionError("node unreachable")
        if job_id not in self.escrow_rows:
            return {"success": False, "message": "escrow not found"}
        self.released.append(job_id)
        return {"success": True, "tx_hash": f"0xrelease_{job_id}"}

    async def refund_escrow(self, job_id: str, body: dict | None = None) -> dict[str, Any] | None:
        if job_id not in self.escrow_rows:
            return {"success": False, "message": "escrow not found"}
        self.refunded.append(job_id)
        return {"success": True, "refund_tx_hash": f"0xrefund_{job_id}"}

    async def verify_escrow(self, job_id: str) -> dict[str, Any] | None:
        row = self.escrow_rows.get(job_id)
        # #5165: a healthy node always knows the lock tx of a locked escrow —
        # rows planted without one get the coherent default so the direct-key
        # ownership proof reads the shape the chain really serves; pins that
        # exercise the proof plant explicit lock_tx_hash shapes.
        if row and str(row.get("state") or "").lower() in {"locked", "funded"} and not row.get("lock_tx_hash"):
            row = dict(row)
            row["lock_tx_hash"] = "0xautolock_" + job_id
        return row

    async def get_block_timestamp(self, height: int, chain_id=None):
        import time as _time

        return _time.time()

    async def find_escrow_lock(self, job_id: str):
        return "0xlock_" + job_id if job_id in self.escrow_rows else None

    async def find_pending_escrow_locks(self, job_id: str, buyer: str, *, limit: int = 500, chain_id=None):
        return []

    async def get_transaction(self, tx_hash: str, chain_id: int | None = None):
        return {
            "status": "confirmed",
            "block_height": 12345,
            "payload": dict(self.tx_payloads.get(tx_hash) or {}),
        }


@pytest.fixture(autouse=True)
async def _clean_tables():
    async with get_session_context() as session:
        await session.execute(delete(MarketJob))
        await session.execute(delete(MarketJobPayment))
        await session.execute(delete(IpfsRentalToken))
        await session.commit()
    yield


@pytest.fixture
async def session() -> AsyncIterator[AsyncSession]:
    """Fresh async session per test, same shape as the sweeper harness."""
    async with get_session_context() as session:
        yield session


@asynccontextmanager
async def _session_factory() -> AsyncIterator[AsyncSession]:
    async with get_session_context() as session:
        yield session


def _sweeper(rpc: KeyedFakeRPC, **kw) -> IpfsRentalSweeper:
    return IpfsRentalSweeper(
        interval_seconds=3600,
        batch_size=10,
        refund_grace_seconds=0,
        rpc_client=rpc,
        session_factory=_session_factory,
        **kw,
    )


async def _plant(
    session: AsyncSession,
    *,
    job_id: str,
    rental_key: str | None = None,
    alias: str | None = None,
    payment_status: str | None = None,
    provider_confirmed: bool = True,
    token_status: str = "active",
    expires_in_past_hours: int = 1,
) -> IpfsRentalToken:
    """The production token shape: escrow_contract_id UNSET (#815), the
    rental keyed by the market job id, the job optionally claiming an alias
    escrow in payload (#2737)."""
    now = datetime.now(UTC)
    payload: dict[str, Any] = {"cid": "QmTest"}
    if provider_confirmed:
        payload["provider_confirmed"] = True
    if alias:
        payload["escrow_job_id"] = alias
    pay_id = None
    if payment_status is not None:
        pay_id = "pay_" + job_id
        session.add(
            MarketJobPayment(
                id=pay_id,
                job_id=job_id,
                amount="1.0",
                status=payment_status,
                escrowed_at=(now - timedelta(hours=2)).replace(tzinfo=None),
            )
        )
    session.add(
        MarketJob(
            id=job_id,
            state="RUNNING",
            payload=payload,
            payment_id=pay_id,
            buyer_address=BUYER.lower(),
            provider_address=PROVIDER.lower(),
        )
    )
    token = IpfsRentalToken(
        access_key="ak_" + job_id,
        access_secret="secret",
        rental_id=rental_key or job_id,
        offer_id="offer-1",
        cid="QmTest",
        buyer_address=BUYER.lower(),
        provider_address=PROVIDER.lower(),
        escrow_contract_id="",
        pinned=True,
        status=token_status,
        created_at=now - timedelta(days=2),
        expires_at=now - timedelta(hours=expires_in_past_hours),
        updated_at=now - timedelta(days=2),
    )
    session.add(token)
    await session.commit()
    return token


@pytest.mark.asyncio
async def test_p1_alias_rental_settles_under_resolved_key(session: AsyncSession) -> None:
    """#5078 the auditor's core repro: a default-path (alias) rental must
    settle the escrow under the coordinator-job alias — pre-fix the settle
    hits the market job id, reads 404, and the provider is never paid."""
    alias = "coordjob_alias_5078"
    await _plant(session, job_id="mktjob_p1", alias=alias)
    rpc = KeyedFakeRPC()
    rpc.escrow_rows[alias] = {
        "job_id": alias,
        "state": "locked",
        "amount": "1.0",
        "buyer": BUYER,
        "provider": PROVIDER,
        "lock_tx_hash": "0xlocktx_" + alias,
    }
    # #5166: the positive control must carry the production proof shape —
    # the signed ESCROW_LOCK's payload names the market job that claims it
    rpc.tx_payloads["0xlocktx_" + alias] = {"market_job_id": "mktjob_p1"}

    await _sweeper(rpc).sweep_once()

    assert rpc.released == [alias], f"settle hit {rpc.released or 'nothing'} — the alias escrow is the real one"
    assert rpc.refunded == []
    async with get_session_context() as s:
        token = await s.get(IpfsRentalToken, "ak_mktjob_p1")
        assert token.status == "released"
        assert token.tx_hash == "0xrelease_" + alias


@pytest.mark.asyncio
async def test_p2_non_alias_rental_still_settles_under_job_id(session: AsyncSession) -> None:
    """Control: a market-keyed escrow releases under the job id both ways."""
    await _plant(session, job_id="mktjob_p2")
    rpc = KeyedFakeRPC()
    rpc.escrow_rows["mktjob_p2"] = {"job_id": "mktjob_p2", "state": "locked", "amount": "1.0"}

    await _sweeper(rpc).sweep_once()

    assert rpc.released == ["mktjob_p2"]
    async with get_session_context() as s:
        token = await s.get(IpfsRentalToken, "ak_mktjob_p2")
        assert token.status == "released"


@pytest.mark.asyncio
async def test_p3_adjudicated_refund_pending_never_releases(session: AsyncSession) -> None:
    """#5079 the auditor's repro: a dispute resolved for the buyer leaves
    the payment refund_pending — the rental sweeper must honour the
    adjudicated state, never release to the provider."""
    await _plant(session, job_id="mktjob_p3", payment_status="refund_pending")
    rpc = KeyedFakeRPC()
    rpc.escrow_rows["mktjob_p3"] = {"job_id": "mktjob_p3", "state": "locked", "amount": "1.0"}

    await _sweeper(rpc).sweep_once()

    assert rpc.released == [], f"the adjudicated refund was overridden: released {rpc.released}"
    assert rpc.refunded == ["mktjob_p3"]
    async with get_session_context() as s:
        token = await s.get(IpfsRentalToken, "ak_mktjob_p3")
        assert token.status == "refunded"


@pytest.mark.asyncio
async def test_p4_unadjudicated_delivered_rental_still_releases(session: AsyncSession) -> None:
    """Control: a normally escrowed payment on a delivered job releases."""
    await _plant(session, job_id="mktjob_p4", payment_status="escrowed")
    rpc = KeyedFakeRPC()
    rpc.escrow_rows["mktjob_p4"] = {"job_id": "mktjob_p4", "state": "locked", "amount": "1.0"}

    await _sweeper(rpc).sweep_once()

    assert rpc.released == ["mktjob_p4"]
    assert rpc.refunded == []


@pytest.mark.asyncio
async def test_p5_expired_unsettled_token_still_covers(session: AsyncSession) -> None:
    """#5080 unit: coverage holds until the settlement has landed or been
    given up — an expired token with no settlement hash is still settling."""
    await _plant(session, job_id="mktjob_p5", token_status="expired")

    assert await active_rental_token_covers(session, "mktjob_p5"), "coverage lapsed while settlement is still owed"


@pytest.mark.asyncio
async def test_p6_terminal_tokens_never_cover(session: AsyncSession) -> None:
    """Controls: landed (released+hash) and given-up (settlement_failed)
    tokens end coverage — only the still-settling window extends it."""
    await _plant(session, job_id="mktjob_p6a", token_status="settlement_failed")
    assert not await active_rental_token_covers(session, "mktjob_p6a")
    token = await session.get(IpfsRentalToken, "ak_mktjob_p6a")
    token.rental_id = "mktjob_p6b"
    token.status = "released"
    token.tx_hash = "0xdone"
    token.access_key = "ak_mktjob_p6b"
    session.add(token)
    await session.commit()
    assert not await active_rental_token_covers(session, "mktjob_p6b")


@pytest.mark.asyncio
async def test_p7_one_failed_release_never_refunds_the_buyer(session: AsyncSession) -> None:
    """#5080 the auditor's exact repro: the release fails once (node
    unreachable), the token sits expired-but-unsettled — and the job
    sweeper must still wait for the rental rail rather than refunding the
    buyer. The retry then pays the provider."""
    now = datetime.now(UTC).replace(tzinfo=None)
    await _plant(session, job_id="mktjob_p7", payment_status="escrowed")
    # the job is already EXPIRED — the state the rental coverage exemption
    # in the job sweeper's refund pass keys on
    job = await session.get(MarketJob, "mktjob_p7")
    job.state = "EXPIRED"
    job.updated_at = now - timedelta(hours=2)
    await session.commit()
    rpc = KeyedFakeRPC()
    rpc.escrow_rows["mktjob_p7"] = {"job_id": "mktjob_p7", "state": "locked", "amount": "1.0"}
    rpc.fail_next_release = True

    rental = _sweeper(rpc)
    await rental.sweep_once()  # the release fails — token expired-unsettled
    async with get_session_context() as s:
        token = await s.get(IpfsRentalToken, "ak_mktjob_p7")
        assert token.status == "expired"
        assert token.tx_hash is None

    job_sweeper = MarketJobSweeper(rpc_client=rpc, session_factory=_session_factory, min_age_seconds=1)
    await job_sweeper.sweep_once()

    async with get_session_context() as s:
        payment = await s.get(MarketJobPayment, "pay_mktjob_p7")
        assert payment.status != "refunded", "the job sweeper refunded out from under the rental rail"
        assert rpc.refunded == [], f"buyer refunded while the rental still owed settlement: {rpc.refunded}"

    await rental.sweep_once()  # the retry releases
    assert rpc.released == ["mktjob_p7"]
