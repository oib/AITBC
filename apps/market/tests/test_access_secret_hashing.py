"""Tests for at-rest hashing of IPFS rental / market-job access secrets.

The plaintext secret is a bearer credential the customer receives once at
purchase; the DB must store only its sha256 digest so a database leak does
not hand out working credentials. ``_migrate_access_secrets`` upgrades
rows written by pre-migration versions on startup.
"""

from __future__ import annotations

import sys
from collections.abc import AsyncIterator
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

from market_service.domain.market import IpfsRentalToken, MarketJob, MarketJobPayment, SoftwareService
from market_service.services.market_service import (
    MarketService,
    hash_access_secret,
    is_hashed_secret,
)
from market_service.storage import get_session_context


@pytest.fixture
async def session() -> AsyncIterator[AsyncSession]:
    async with get_session_context() as session:
        yield session


def _unique(prefix: str) -> str:
    """Per-attempt unique key — pytest-rerunfailures retries share the session DB."""
    from uuid import uuid4

    return f"{prefix}_{uuid4().hex[:8]}"


def _token_data(access_key: str, secret: str) -> dict[str, Any]:
    return {
        "access_key": access_key,
        "access_secret": secret,
        "rental_id": f"rental_{access_key}",
        "offer_id": "offer-1",
        "cid": "QmTest",
        "buyer_address": "0xab0797Ae8cfF09B313c71cAb2f894B342b6e1d76",
        "provider_address": "0x241D3e44d42b6d4c270d0231780913f14386d90C",
        "escrow_contract_id": f"escrow_{access_key}",
        "status": "active",
    }


# #2623: new rental tokens must bind to a resolvable market job and carry
# the job provider's wallet signature — the hashing tests register through
# that path so they exercise the same contract the route enforces.
PROVIDER_KEY = "0x" + "44" * 32
BUYER_KEY = "0x" + "33" * 32


def _addr(private_key: str) -> str:
    from aitbc.crypto.crypto import derive_ethereum_address

    return derive_ethereum_address(private_key)


def _proof(private_key: str, route: str, binding: dict) -> dict[str, Any]:
    import time

    from aitbc.crypto.crypto import sign_transaction_data
    from aitbc.market.job_request_signature import jobs_request_message
    from aitbc.utils.chain_id import resolve_chain_id
    from market_service.config import settings

    address = _addr(private_key)
    chain_id = settings.default_chain_id or resolve_chain_id()
    issued_at = int(time.time())
    return {
        "signer_address": address,
        "chain_id": chain_id,
        "issued_at": issued_at,
        "signature": sign_transaction_data(
            jobs_request_message(address, chain_id, issued_at, route, binding=binding), private_key
        ),
    }


async def _make_job(svc: MarketService) -> str:
    created = await svc.create_market_job(
        {
            "service_type": "ipfs",
            "buyer_address": _addr(BUYER_KEY),
            "provider_address": _addr(PROVIDER_KEY),
            "payload": {"cid": "QmTest", "size": 10},
            "payment": {"amount": "1.0"},
        }
    )
    return created["job_id"]


async def _register(svc: MarketService, session: AsyncSession, access_key: str, secret: str, rental_id: str) -> dict[str, Any]:
    job = await session.get(MarketJob, rental_id)
    assert job is not None
    binding = {
        "rental_id": rental_id,
        "cid": str((job.payload or {}).get("cid") or ""),
        "buyer_address": str(job.buyer_address or ""),
        "provider_address": str(job.provider_address or ""),
    }
    return await svc.register_ipfs_rental_token(
        {
            "access_key": access_key,
            "access_secret": secret,
            "rental_id": rental_id,
            **_proof(PROVIDER_KEY, "/v1/market/ipfs/rental-token", binding),
        }
    )


@pytest.mark.asyncio
async def test_register_stores_digest_not_plaintext(session: AsyncSession) -> None:
    svc = MarketService(session)
    ak1 = _unique("ak1")
    rental_id = await _make_job(svc)
    await _register(svc, session, ak1, "plain-secret", rental_id)

    stored = await svc.get_ipfs_rental_token(ak1, "plain-secret")
    assert stored is not None

    row = await session.get(IpfsRentalToken, ak1)
    assert row is not None
    assert is_hashed_secret(row.access_secret)
    assert row.access_secret == hash_access_secret("plain-secret")
    assert "plain-secret" not in row.access_secret


@pytest.mark.asyncio
async def test_wrong_secret_rejected(session: AsyncSession) -> None:
    svc = MarketService(session)
    ak2 = _unique("ak2")
    rental_id = await _make_job(svc)
    await _register(svc, session, ak2, "right-secret", rental_id)
    assert await svc.get_ipfs_rental_token(ak2, "wrong-secret") is None


@pytest.mark.asyncio
async def test_upsert_rehashes_new_secret(session: AsyncSession) -> None:
    svc = MarketService(session)
    ak3 = _unique("ak3")
    rental_id = await _make_job(svc)
    await _register(svc, session, ak3, "first-secret", rental_id)
    await _register(svc, session, ak3, "second-secret", rental_id)

    assert await svc.get_ipfs_rental_token(ak3, "first-secret") is None
    assert await svc.get_ipfs_rental_token(ak3, "second-secret") is not None


@pytest.mark.asyncio
async def test_legacy_plaintext_row_still_verifies(session: AsyncSession) -> None:
    """Rows written before the migration keep working until init_db rewrites them."""
    akl = _unique("akl")
    token = IpfsRentalToken(**_token_data(akl, "legacy-secret"))
    session.add(token)
    await session.commit()

    svc = MarketService(session)
    assert await svc.get_ipfs_rental_token(akl, "legacy-secret") is not None


@pytest.mark.asyncio
async def test_job_payload_secret_hashed(session: AsyncSession) -> None:
    svc = MarketService(session)
    jak = _unique("jak")
    # #1564: create_market_job rejects unknown offer_ids — register the offer.
    session.add(SoftwareService(service_type="ipfs", offer_id="offer-1"))
    await session.commit()
    job = await svc.create_market_job(
        {
            "offer_id": "offer-1",
            "service_type": "ipfs",
            "buyer_address": "0xab0797Ae8cfF09B313c71cAb2f894B342b6e1d76",
            "provider_address": "0x241D3e44d42b6d4c270d0231780913f14386d90C",
            "payload": {
                "cid": "QmTest",
                "access_key": jak,
                "access_secret": "job-secret",
            },
            "payment": {"amount": "1.0"},
        }
    )
    job_id = job["job_id"]

    row = await session.get(MarketJob, job_id)
    assert row is not None
    assert is_hashed_secret(row.payload["access_secret"])
    assert "job-secret" not in row.payload["access_secret"]

    # #2322: the token only verifies while the job's escrow is locked —
    # stub the on-chain read for this hashing-focused test.
    class _LockedEscrow:
        async def verify_escrow(self, job_id: str):
            return {
                "job_id": job_id,
                "state": "locked",
                "amount": "1.0",
                "buyer": "0xab0797Ae8cfF09B313c71cAb2f894B342b6e1d76",
                "provider": "0x241D3e44d42b6d4c270d0231780913f14386d90C",
                # #5165: the healthy-node shape — locked escrows carry their lock tx
                "lock_tx_hash": "0xautolock_" + job_id,
            }

        async def get_transaction(self, tx_hash: str, chain_id=None):
            if tx_hash.startswith("0xautolock_"):
                return {"tx_hash": tx_hash, "block_height": 1, "payload": {}}
            return None

        async def get_block_timestamp(self, height: int, chain_id=None):
            import time as _time

            return _time.time()

    svc._rpc_client = _LockedEscrow()  # type: ignore[assignment]
    assert await svc.get_market_job_access_token(jak, "job-secret") is not None
    assert await svc.get_market_job_access_token(jak, "nope") is None


@pytest.mark.asyncio
async def test_migrate_access_secrets_upgrades_plaintext_rows(session: AsyncSession) -> None:
    """The startup migration hashes rows written by pre-migration versions."""
    from market_service import storage

    akm = _unique("akm")
    jakm = _unique("jakm")
    token = IpfsRentalToken(**_token_data(akm, "old-plaintext"))
    session.add(token)
    job = MarketJob(
        offer_id="offer-1",
        service_type="ipfs",
        buyer_address="0xab0797ae8cff09b313c71cab2f894b342b6e1d76",
        provider_address="0x241d3e44d42b6d4c270d0231780913f14386d90c",
        state="RUNNING",
        access_key=jakm,  # denormalized column — create_market_job copies it from payload
        payload={"cid": "QmX", "access_key": jakm, "access_secret": "old-job-secret"},
    )
    session.add(job)
    await session.flush()
    # #2322: the access-token check requires a payment row in a verified
    # escrowed state — seed one so the migrated secret can still verify.
    payment = MarketJobPayment(
        job_id=job.id,
        amount=Decimal("1.0"),
        status="escrowed",
    )
    session.add(payment)
    await session.flush()
    job.payment_id = payment.id
    await session.commit()

    await storage._migrate_access_secrets()  # noqa: SLF001

    await session.refresh(token)
    await session.refresh(job)
    assert is_hashed_secret(token.access_secret)
    assert is_hashed_secret(job.payload["access_secret"])

    svc = MarketService(session)

    # #5165: the job access check re-proves escrow ownership live — the
    # migrated row verifies against the coherent healthy-node shape.
    class _MigratedEscrow:
        async def verify_escrow(self, job_id: str):
            return {
                "job_id": job_id,
                "state": "locked",
                "amount": "1.0",
                "buyer": "0xab0797Ae8cfF09B313c71cAb2f894B342b6e1d76",
                "provider": "0x241D3e44d42b6d4c270d0231780913f14386d90C",
                "lock_tx_hash": "0xautolock_" + job_id,
            }

        async def get_transaction(self, tx_hash: str, chain_id=None):
            if tx_hash.startswith("0xautolock_"):
                return {"tx_hash": tx_hash, "block_height": 1, "payload": {}}
            return None

        async def get_block_timestamp(self, height: int, chain_id=None):
            import time as _time

            return _time.time()

    svc._rpc_client = _MigratedEscrow()  # type: ignore[assignment]
    assert await svc.get_ipfs_rental_token(akm, "old-plaintext") is not None
    assert await svc.get_market_job_access_token(jakm, "old-job-secret") is not None


def test_access_endpoint_requires_api_key() -> None:
    """The job access endpoint must not serve credentials unauthenticated."""
    from fastapi.testclient import TestClient

    from market_service.main import app

    client = TestClient(app)
    response = client.get("/v1/market/jobs/some-job/access")
    # 401/403 = rejected with a configured key; 501 = no key configured
    # (APIKeyAuthenticator fails closed either way).
    assert response.status_code in (401, 403, 501)


@pytest.mark.asyncio
async def test_expired_ipfs_token_rejected_without_typeerror(session: AsyncSession) -> None:
    """#1575: expires_at is a naive-UTC column; the expiry compare must stay
    naive-vs-naive (SQLite round-trip) — never TypeError against an aware
    clock."""
    from datetime import UTC, datetime, timedelta

    ak = _unique("ake")
    token = IpfsRentalToken(**_token_data(ak, "exp-secret"))
    token.expires_at = (datetime.now(UTC) - timedelta(hours=1)).replace(tzinfo=None)
    session.add(token)
    await session.commit()

    svc = MarketService(session)
    assert await svc.get_ipfs_rental_token(ak, "exp-secret") is None

    row = await session.get(IpfsRentalToken, ak)
    assert row is not None
    assert row.status == "expired"


@pytest.mark.asyncio
async def test_migrate_access_secrets_pages_scan(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    """#3838: the startup migration keyset-pages both tables — one SELECT per
    page, not a single full-table materialization of every row (MarketJob
    .payload carries multi-KB JSON) on every boot."""
    from market_service import storage

    monkeypatch.setattr(storage, "_MIGRATE_ACCESS_SECRETS_PAGE_SIZE", 1)

    selects: list[object] = []
    real_session_cls = storage.AsyncSession

    class _CountingSession(real_session_cls):  # type: ignore[misc]
        async def execute(self, statement: object, *args: Any, **kwargs: Any) -> Any:
            selects.append(statement)
            return await super().execute(statement, *args, **kwargs)

    monkeypatch.setattr(storage, "AsyncSession", _CountingSession)

    tokens = [IpfsRentalToken(**_token_data(_unique("akpg"), f"paged-secret-{i}")) for i in range(2)]
    jobs = [
        MarketJob(
            service_type="ipfs",
            state="RUNNING",
            access_key=_unique("jakpg"),
            payload={"cid": "QmPaged", "access_secret": f"paged-job-secret-{i}"},
        )
        for i in range(2)
    ]
    for row in (*tokens, *jobs):
        session.add(row)
    await session.commit()

    await storage._migrate_access_secrets()  # noqa: SLF001

    # Page size 1 forces multiple SELECTs per table (rows + terminating
    # empty page); the old whole-table scan issued exactly two.
    assert len(selects) > 2
    for token in tokens:
        await session.refresh(token)
        assert is_hashed_secret(token.access_secret)
    for job in jobs:
        await session.refresh(job)
        assert is_hashed_secret(job.payload["access_secret"])
