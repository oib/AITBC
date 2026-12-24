"""#5189 AUDIT-IPFS-SUB-STORAGE-NOT-ENFORCED-1, market half — a member may not
store more on the island's nodes than they booked and paid for.

The subscription quota lived only in the chain record nothing read: 1 byte
booked the same storage as 1 PiB (the auditor's bold row). The market is where
data is accepted — creation declares the size, pin-confirm writes the attested
size — so the enforcement lives at both points, summing the buyer's active
ipfs jobs over ALL offers (the auditor's meaning: what the island's own nodes
keep for this member) against the sum of the member's unexpired subscription
quotas read from the chain database.

Pin classes:
  defect  — over-quota writes fail against unfixed code (which has no check)
  control — within-quota writes, the non-member residual, and the missing-db
            inertness pass both before and after
"""

from __future__ import annotations

import os
import sqlite3

import pytest
from datetime import UTC, datetime
from pathlib import Path

from aitbc.crypto.signature_recovery import canonical_address
from market_service.domain.market import MarketJob, MarketJobPayment, SoftwareService
from market_service.services.market_service import MarketService
from market_service.storage import get_session_context

pytestmark = pytest.mark.asyncio

_BUYER = "0x" + "11" * 20
_PROVIDER = "0x" + "22" * 20
CHAIN_ID = os.environ.get("CHAIN_ID", "ait-testchain")
HEAD = 1000


def _chain_db_path() -> Path:
    data_dir = Path(os.environ["AITBC_DATA_DIR"])
    return data_dir / CHAIN_ID / "chain.db"


def _scratch_chain_db(
    tmp_workdir: Path | None = None,
    *,
    rows: list[tuple[str, int, int]],
    corrupt: bool = False,
) -> None:
    """Write a minimal scratch chain.db the enforcement reads: a block row at
    HEAD plus the given (member, quota_bytes, expires_at_block) subscription
    rows. ``corrupt`` writes a present-but-unreadable file instead."""
    path = _chain_db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        path.unlink()
    if corrupt:
        path.write_bytes(b"this is not a sqlite database")
        return
    conn = sqlite3.connect(str(path))
    conn.execute("CREATE TABLE block (chain_id TEXT, height INTEGER)")
    conn.execute(
        "CREATE TABLE ipfs_subscription (chain_id TEXT, island_id TEXT, member_address TEXT,"
        " quota_bytes INTEGER, expires_at_block INTEGER, used_bytes INTEGER)"
    )
    conn.execute("INSERT INTO block (chain_id, height) VALUES (?, ?)", (CHAIN_ID, HEAD))
    for member, quota, expires in rows:
        conn.execute(
            "INSERT INTO ipfs_subscription (chain_id, island_id, member_address, quota_bytes,"
            " expires_at_block, used_bytes) VALUES (?, ?, ?, ?, ?, 0)",
            (CHAIN_ID, "isl_test", member, quota, expires),
        )
    conn.commit()
    conn.close()


@pytest.fixture(autouse=True)
def _clean_chain_db():
    """No leakage between pins — each seeds exactly the subscription state it needs."""
    yield
    path = _chain_db_path()
    if path.exists():
        path.unlink()


async def _seed_offer(offer_id: str, disk_quota_mb: int | None = None) -> None:
    async with get_session_context() as session:
        session.add(SoftwareService(service_type="ipfs", offer_id=offer_id, disk_quota_mb=disk_quota_mb))
        await session.commit()


async def _create_job(offer_id: str, size: int | None, buyer: str = _BUYER) -> dict:
    payload: dict = {"cid": "QmSub"}
    if size is not None:
        payload["size"] = size
    async with get_session_context() as session:
        svc = MarketService(session)
        return await svc.create_market_job(
            {
                "service_type": "ipfs",
                "buyer_address": buyer,
                "provider_address": _PROVIDER,
                "offer_id": offer_id,
                "payload": payload,
                "payment": {"amount": "1.0"},
            }
        )


async def _seed_active_job(offer_id: str, size: int, job_tag: str, buyer: str = _BUYER) -> str:
    """An active (QUEUED) ipfs job already carrying ``size`` — the pre-existing
    usage a new write must add to."""
    created = await _create_job(offer_id, None, buyer=buyer)
    job_id = created["job_id"]
    async with get_session_context() as session:
        job = await session.get(MarketJob, job_id)
        assert job is not None
        payload = dict(job.payload or {})
        payload["size"] = size
        job.payload = payload
        session.add(job)
        await session.commit()
    return job_id


async def _escrowed_job(offer_id: str, buyer: str = _BUYER) -> str:
    """Live QUEUED ipfs job with escrowed payment — reaches the pin-confirm write."""
    created = await _create_job(offer_id, None, buyer=buyer)
    job_id = created["job_id"]
    async with get_session_context() as session:
        job = await session.get(MarketJob, job_id)
        assert job is not None and job.payment_id
        payment = await session.get(MarketJobPayment, job.payment_id)
        assert payment is not None
        payment.status = "escrowed"
        payment.escrowed_at = datetime.now(UTC).replace(tzinfo=None)
        session.add(payment)
        await session.commit()
    return job_id


async def _post_pin_confirm(job_id: str, body: dict):
    from fastapi.testclient import TestClient
    from market_service.main import app

    with TestClient(app) as client:
        return client.post(f"/v1/market/jobs/{job_id}/pin-confirm", json=body)


def _buyer(tag: str) -> str:
    """A unique buyer per pin — the usage aggregate spans all of a buyer's
    active jobs, and the throwaway market db persists across the suite, so
    pins must never share a buyer or they contaminate each other's usage."""
    return canonical_address("0x" + tag.encode().hex().rjust(40, "0")[-40:])


_MEMBER = canonical_address(_BUYER)


class TestCreationEnforcement:
    async def test_p1_one_byte_booking_refuses_a_two_byte_job(self):
        """Defect pin — the auditor's bold row at creation: the 1-byte booking
        buys at most 1 byte, not the same storage as 1 PiB."""
        buyer = _buyer("p1")
        _scratch_chain_db(rows=[(buyer, 1, HEAD + 100)])
        await _seed_offer("offer-p1")
        with pytest.raises(ValueError, match="subscription quota"):
            await _create_job("offer-p1", 2, buyer=buyer)

    async def test_p2_within_booking_accepted(self):
        """Control: a member well inside their booking stores freely — passes
        before and after."""
        buyer = _buyer("p2")
        _scratch_chain_db(rows=[(buyer, 1024**3, HEAD + 100)])
        await _seed_offer("offer-p2")
        created = await _create_job("offer-p2", 100, buyer=buyer)
        assert created["job_id"]

    async def test_p3_usage_accumulates_across_offers(self):
        """Defect pin: 90 bytes already stored on one offer + a 20-byte job on
        another exceed the 100-byte booking — over ALL offers, as the auditor
        defined the meaning."""
        buyer = _buyer("p3")
        _scratch_chain_db(rows=[(buyer, 100, HEAD + 100)])
        await _seed_offer("offer-p3a")
        await _seed_offer("offer-p3b")
        await _seed_active_job("offer-p3a", 90, "first", buyer=buyer)
        with pytest.raises(ValueError, match="subscription quota"):
            await _create_job("offer-p3b", 20, buyer=buyer)

    async def test_p6_expired_subscription_books_nothing(self):
        """Defect pin: every row expired -> quota 0 — the member must renew
        before storing more."""
        buyer = _buyer("p6")
        _scratch_chain_db(rows=[(buyer, 1024**3, HEAD - 1)])
        await _seed_offer("offer-p6")
        with pytest.raises(ValueError, match="subscription quota"):
            await _create_job("offer-p6", 1, buyer=buyer)

    async def test_p8_non_member_creation_is_inert(self):
        """Control documenting the residual: a buyer with no subscription rows
        is not a member — enforcement does not apply (passes before and after).
        The non-member bypass is the row's documented residual, not its defect."""
        _scratch_chain_db(rows=[])
        await _seed_offer("offer-p8")
        created = await _create_job("offer-p8", 10**6)
        assert created["job_id"]

    async def test_p10_present_but_unreadable_store_refuses(self):
        """Defect pin, fail-closed posture: the subscription store exists but
        cannot be read — the write must be refused, never guessed."""
        _scratch_chain_db(rows=[], corrupt=True)
        await _seed_offer("offer-p10")
        with pytest.raises(ValueError, match="inconclusive"):
            await _create_job("offer-p10", 1, buyer=_buyer("p10"))


class TestPinConfirmEnforcement:
    async def test_p4_pin_confirm_over_quota_refused(self):
        """Defect pin — the auditor's direction, second enforcement point: the
        attested size may not push the member past their booking."""
        buyer = _buyer("p4")
        _scratch_chain_db(rows=[(buyer, 100, HEAD + 100)])
        await _seed_offer("offer-p4", disk_quota_mb=1)
        job_id = await _escrowed_job("offer-p4", buyer=buyer)
        r = await _post_pin_confirm(job_id, {"size": 101})
        assert r.status_code == 400

    async def test_p5_pin_confirm_within_quota_accepted(self):
        """Control: within the booking the attestation lands — passes before
        and after."""
        buyer = _buyer("p5")
        _scratch_chain_db(rows=[(buyer, 1024**3, HEAD + 100)])
        await _seed_offer("offer-p5", disk_quota_mb=1)
        job_id = await _escrowed_job("offer-p5", buyer=buyer)
        r = await _post_pin_confirm(job_id, {"size": 100})
        assert r.status_code == 200

    async def test_p9_pin_confirm_counts_existing_usage_across_offers(self):
        """Defect pin: the attested 60 bytes join 50 already stored elsewhere —
        110 over the 100-byte booking, even though this job alone would fit."""
        buyer = _buyer("p9")
        _scratch_chain_db(rows=[(buyer, 100, HEAD + 100)])
        await _seed_offer("offer-p9a")
        await _seed_offer("offer-p9b", disk_quota_mb=1)
        await _seed_active_job("offer-p9a", 50, "other", buyer=buyer)
        job_id = await _escrowed_job("offer-p9b", buyer=buyer)
        r = await _post_pin_confirm(job_id, {"size": 60})
        assert r.status_code == 400

    async def test_p11_pin_confirm_replaces_the_jobs_own_previous_size(self):
        """Control: re-confirming a job replaces its counted size rather than
        adding — the projection discounts the job's own previous bytes."""
        buyer = _buyer("p11")
        _scratch_chain_db(rows=[(buyer, 100, HEAD + 100)])
        await _seed_offer("offer-p11", disk_quota_mb=1)
        job_id = await _escrowed_job("offer-p11", buyer=buyer)
        async with get_session_context() as session:
            job = await session.get(MarketJob, job_id)
            payload = dict(job.payload or {})
            payload["size"] = 80
            job.payload = payload
            session.add(job)
            await session.commit()
        r = await _post_pin_confirm(job_id, {"size": 90})
        assert r.status_code == 200


class TestMissingStoreInertness:
    async def test_p12_no_chain_db_means_no_enforcement(self):
        """Control: no chain database at all -> no subscription state exists —
        enforcement is inert (passes before and after)."""
        await _seed_offer("offer-p12")
        created = await _create_job("offer-p12", 10**6)
        assert created["job_id"]
