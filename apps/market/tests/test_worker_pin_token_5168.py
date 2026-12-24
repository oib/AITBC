"""#5168 AUDIT-MKT-RENTAL-WORKER-TOKEN-1 — a rental confirmed only by the
provider's automatic worker must settle as a rental, not refund at expiry.

The auditor's repro: the miner's automatic IPFS pinning worker pin-confirms
(signed, no market key — it never holds one) but never calls the separate
rental-token registration — only the manual `market provider-pin` CLI does.
Without the token the job sweeper treats the delivered rental as unfinished
at expiry and refunds the buyer.

The fix this file pins: a valid provider pin attestation itself puts the
rental on the token rail — the market synthesizes the IpfsRentalToken when
the signed confirmation lands, so *every* provider tool (worker, CLI, any
future caller of the same attestation route) settles as a rental. The
attestation is the same provider authority the registration signature
proved, so no separate signed registration step is needed.

Pins:
- P1 the auditor's core scenario end-to-end: worker-shaped confirm, expiry,
  both sweepers — provider paid, buyer never refunded.
- P2 the synthesized token's shape: job-authoritative binding, settlement
  clock inherited from the job, plaintext secret never stored.
- P3 the worker's own path at the route: provider signature, no market key.
- P4/P5 controls: unsigned informational confirms and non-ipfs jobs mint
  no token.
- P6 idempotency: re-confirm and CLI-shaped registration upsert cleanly.
- P7 payload without access credentials — generated server-side, readable
  by the buyer in the payload, stored hashed in the token.
- P8 regression control: an unconfirmed rental still refunds the buyer.
"""

from __future__ import annotations

import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

from market_service.domain.market import IpfsRentalToken, MarketJob, MarketJobPayment, SoftwareService
from market_service.services.ipfs_rental_sweeper import IpfsRentalSweeper
from market_service.services.market_job_sweeper import MarketJobSweeper
from market_service.services.market_service import MarketService
from market_service.storage import get_session_context

pytestmark = pytest.mark.asyncio

BUYER = "0xab0797Ae8cfF09B313c71cAb2f894B342b6e1d76"
PROVIDER = "0x241D3e44d42b6d4c270d0231780913f14386d90C"


class KeyedFakeRPC:
    """The auditor's fake-node shape: escrow rows exist under keys and a
    settle against a missing key fails the way the real node answers."""

    def __init__(self) -> None:
        self.escrow_rows: dict[str, dict] = {}
        self.tx_payloads: dict[str, dict] = {}
        self.released: list[str] = []
        self.refunded: list[str] = []

    async def release_escrow(self, job_id: str, body: dict | None = None) -> dict[str, Any] | None:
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
        return self.escrow_rows.get(job_id)

    async def find_escrow_lock(self, job_id: str):
        return "0xlock_" + job_id if job_id in self.escrow_rows else None

    async def find_pending_escrow_locks(self, job_id: str, buyer: str, *, limit: int = 500, chain_id=None):
        return []

    async def get_transaction(self, tx_hash: str, chain_id: int | None = None):
        # composed with #5165: lock txs serve their payloads per hash —
        # the ownership proof reads the signed ESCROW_LOCK binding
        return {
            "status": "confirmed",
            "block_height": 12345,
            "payload": dict(self.tx_payloads.get(tx_hash) or {}),
        }

    async def get_block_timestamp(self, height: int, chain_id: int | None = None):
        return None


@pytest.fixture(autouse=True)
async def _clean_tables():
    async with get_session_context() as session:
        await session.execute(delete(MarketJob))
        await session.execute(delete(MarketJobPayment))
        await session.execute(delete(IpfsRentalToken))
        await session.execute(delete(SoftwareService))
        await session.commit()
    yield


@pytest.fixture
async def session() -> AsyncIterator[AsyncSession]:
    async with get_session_context() as s:
        yield s


@asynccontextmanager
async def _session_factory() -> AsyncIterator[AsyncSession]:
    async with get_session_context() as s:
        yield s


def _rental_sweeper(rpc: KeyedFakeRPC, **kw) -> IpfsRentalSweeper:
    return IpfsRentalSweeper(
        interval_seconds=3600,
        batch_size=10,
        refund_grace_seconds=0,
        rpc_client=rpc,
        session_factory=_session_factory,
        **kw,
    )


def _job_sweeper(rpc: KeyedFakeRPC, **kw) -> MarketJobSweeper:
    return MarketJobSweeper(
        interval_seconds=3600,
        min_age_seconds=1,
        refund_grace_seconds=0,
        batch_size=10,
        rpc_client=rpc,
        session_factory=_session_factory,
        **kw,
    )


async def _seed_rental(
    *,
    job_id: str,
    with_creds: bool = True,
    service_type: str = "ipfs",
    expires_in_hours: float = 1.0,
) -> None:
    """A paid ipfs rental in the post-purchase shape: QUEUED, payment
    escrowed, payload carrying what the buyer CLI wrote."""
    now = datetime.now(UTC).replace(tzinfo=None)
    expires = now + timedelta(hours=expires_in_hours)
    payload: dict[str, Any] = {"cid": "QmWorker", "size": 10, "pinned": False}
    if with_creds:
        payload["access_key"] = "ak_" + job_id
        payload["access_secret"] = "secret_" + job_id
    async with get_session_context() as s:
        pay = MarketJobPayment(
            id="pay_" + job_id,
            job_id=job_id,
            amount="1.0",
            status="escrowed",
            escrowed_at=now - timedelta(hours=1),
            updated_at=now - timedelta(hours=1),
        )
        s.add(pay)
        s.add(
            MarketJob(
                id=job_id,
                service_type=service_type,
                state="QUEUED",
                buyer_address=BUYER,
                provider_address=PROVIDER,
                offer_id="offer-5168",
                payload=payload,
                payment_id=pay.id,
                payment_status="escrowed",
                expires_at=expires,
                created_at=now - timedelta(hours=2),
                updated_at=now - timedelta(hours=2),
            )
        )
        await s.commit()


async def _worker_confirm(job_id: str, size: int = 10, provider_confirmed: bool = True) -> None:
    """The worker's own service-plane call: what the route passes after the
    provider-signature gate — signed attestation, no market key involved."""
    async with get_session_context() as s:
        svc = MarketService(s)
        await svc.confirm_market_job_pin(job_id, size=size, provider_confirmed=provider_confirmed)


async def _age_out(job_id: str) -> None:
    """Time-travel the rental past expiry and past the sweepers' age gates."""
    past = datetime.now(UTC).replace(tzinfo=None) - timedelta(hours=2)
    async with get_session_context() as s:
        job = await s.get(MarketJob, job_id)
        assert job is not None
        job.expires_at = past
        job.updated_at = past
        s.add(job)
        token = (await s.execute(select(IpfsRentalToken).where(IpfsRentalToken.rental_id == job_id))).scalar_one_or_none()
        if token is not None:
            token.expires_at = past
            s.add(token)
        await s.commit()


async def _reage(job_id: str) -> None:
    """The expiry/cancel flips stamp ``updated_at = now``; the refund scan
    only reads rows older than min_age, so test-time sweeps re-age the row
    between passes exactly as wall-clock minutes would in production."""
    past = datetime.now(UTC).replace(tzinfo=None) - timedelta(hours=2)
    async with get_session_context() as s:
        job = await s.get(MarketJob, job_id)
        if job is not None:
            job.updated_at = past
            s.add(job)
        await s.commit()


async def _tokens_for(job_id: str) -> list[IpfsRentalToken]:
    async with get_session_context() as s:
        rows = await s.execute(select(IpfsRentalToken).where(IpfsRentalToken.rental_id == job_id))
        return list(rows.scalars().all())


async def test_p1_worker_confirmed_rental_pays_provider_at_expiry() -> None:
    """The auditor's matrix row: same job, same signed confirmation, no
    manual token registration — after expiry the provider is paid, never
    the buyer refunded."""
    job_id = "mktjob_5168_p1"
    await _seed_rental(job_id=job_id)
    rpc = KeyedFakeRPC()
    # composed with #5165: the direct-key escrow must be a legitimate one —
    # lock_tx_hash + the signed ESCROW_LOCK naming this job — because the
    # release at expiry is ownership-proof-gated now
    rpc.escrow_rows[job_id] = {
        "job_id": job_id,
        "state": "locked",
        "amount": "1.0",
        "buyer": BUYER,
        "provider": PROVIDER,
        "lock_tx_hash": "0xlocktx_" + job_id,
    }
    rpc.tx_payloads["0xlocktx_" + job_id] = {"market_job_id": job_id}

    await _worker_confirm(job_id)
    await _age_out(job_id)

    # The threat order: the job sweeper runs first — it must skip the
    # covered rental entirely (no refund flip, no chain refund).
    for _ in range(3):
        await _job_sweeper(rpc).sweep_once()
        await _reage(job_id)
    assert rpc.refunded == [], f"the job sweeper refunded a delivered rental: {rpc.refunded}"

    await _rental_sweeper(rpc).sweep_once()

    assert rpc.released == [job_id], f"provider never paid: released={rpc.released} refunded={rpc.refunded}"
    assert rpc.refunded == []
    async with get_session_context() as s:
        payment = await s.get(MarketJobPayment, "pay_" + job_id)
        assert payment is not None and payment.status != "refunded"


async def test_p2_confirm_synthesizes_job_bound_token() -> None:
    """The token exists right after the signed confirmation, bound to the
    job's authoritative parties/CID and inheriting the settlement clock;
    the secret is never stored plaintext."""
    job_id = "mktjob_5168_p2"
    await _seed_rental(job_id=job_id)

    await _worker_confirm(job_id)

    tokens = await _tokens_for(job_id)
    assert len(tokens) == 1, f"expected exactly one synthesized token, got {len(tokens)}"
    token = tokens[0]
    assert token.rental_id == job_id
    assert token.cid == "QmWorker"
    assert token.status == "active"
    assert token.pinned is True
    assert token.access_key == "ak_" + job_id
    async with get_session_context() as s:
        job = await s.get(MarketJob, job_id)
        assert job is not None
        assert token.expires_at == job.expires_at, "the settlement clock must be the job's"
    from market_service.services.market_service.shared import is_hashed_secret

    assert is_hashed_secret(token.access_secret or ""), "plaintext secret stored in the token"


async def test_p3_route_level_worker_path_mints_token() -> None:
    """The worker's exact wire shape at the real route: provider wallet
    signature over the pin-confirm route + binding, NO market API key —
    the attestation alone must put the rental on the token rail."""
    import time

    from fastapi.testclient import TestClient

    from aitbc.crypto.crypto import derive_ethereum_address, sign_transaction_data
    from aitbc.market.job_request_signature import jobs_request_message
    from market_service.main import app

    job_id = "mktjob_5168_p3"
    await _seed_rental(job_id=job_id)
    # The provider signature must verify against the job's provider — use a
    # real keypair and re-point the job's provider/offer-less address at it.
    provider_key = "0x" + "42" * 32
    provider_addr = derive_ethereum_address(provider_key)
    async with get_session_context() as s:
        job = await s.get(MarketJob, job_id)
        assert job is not None
        job.provider_address = provider_addr
        s.add(job)
        # The pin-attestation gate (#2617) resolves the signer through the
        # offer's SoftwareService row — job.provider_address is caller-
        # writable and never authoritative for this gate.
        s.add(SoftwareService(service_type="ipfs", offer_id="offer-5168", provider_address=provider_addr, model="ipfs"))
        await s.commit()

    route = f"/v1/market/jobs/{job_id}/pin-confirm"
    binding = {"cid": "QmWorker", "size": 10}
    chain_id = "ait-testchain"
    issued_at = int(time.time())
    signature = sign_transaction_data(
        jobs_request_message(provider_addr, chain_id, issued_at, route, binding=binding), provider_key
    )

    client = TestClient(app)
    response = client.post(
        route,
        json={
            "size": 10,
            "provider_confirmed": True,
            "binding": binding,
            "signer_address": provider_addr,
            "chain_id": chain_id,
            "issued_at": issued_at,
            "signature": signature,
        },
    )

    assert response.status_code == 200, f"the worker's attestation was refused: {response.status_code} {response.text[:200]}"
    tokens = await _tokens_for(job_id)
    assert len(tokens) == 1, f"the route-level worker path minted {len(tokens)} tokens, expected 1"


async def test_p4_unsigned_informational_confirm_mints_no_token() -> None:
    """Control: an unsigned size/pin_tx_hash report never puts the rental on
    the token rail — informational writes are not delivery proof."""
    job_id = "mktjob_5168_p4"
    await _seed_rental(job_id=job_id)

    await _worker_confirm(job_id, provider_confirmed=False)

    assert await _tokens_for(job_id) == []


async def test_p5_non_ipfs_confirm_mints_no_token() -> None:
    """Control: the token rail is ipfs-specific — a signed confirmation on a
    non-ipfs job must not mint one."""
    job_id = "mktjob_5168_p5"
    await _seed_rental(job_id=job_id, service_type="ollama")

    await _worker_confirm(job_id)

    assert await _tokens_for(job_id) == []


async def test_p6_reconfirm_and_cli_registration_stay_single() -> None:
    """Idempotency: a repeated confirmation must not duplicate the token,
    and the manual CLI registration after it lands as a clean upsert of the
    same row — exactly one token covers the rental throughout."""
    job_id = "mktjob_5168_p6"
    await _seed_rental(job_id=job_id)

    await _worker_confirm(job_id)
    await _worker_confirm(job_id)
    tokens = await _tokens_for(job_id)
    assert len(tokens) == 1, "re-confirmation duplicated the token"
    async with get_session_context() as s:
        job = await s.get(MarketJob, job_id)
        assert job is not None
        assert (job.payload or {}).get("access_key") == tokens[0].access_key, (
            "re-confirmation must not rotate the buyer's key away from the covering token"
        )

    # The manual CLI flow's second step: register the same token explicitly
    # (provider-signed, same binding) — an upsert, not a duplicate.
    import time

    from aitbc.crypto.crypto import derive_ethereum_address, sign_transaction_data
    from aitbc.market.job_request_signature import jobs_request_message

    provider_key = "0x" + "42" * 32
    provider_addr = derive_ethereum_address(provider_key)
    async with get_session_context() as s:
        job = await s.get(MarketJob, job_id)
        assert job is not None
        job.provider_address = provider_addr
        job.offer_id = None
        s.add(job)
        await s.commit()

        svc = MarketService(s)
        chain_id = "ait-testchain"
        issued_at = int(time.time())
        binding = {
            "rental_id": job_id,
            "cid": "QmWorker",
            "buyer_address": BUYER,
            "provider_address": provider_addr,
        }
        signature = sign_transaction_data(
            jobs_request_message(provider_addr, chain_id, issued_at, "/v1/market/ipfs/rental-token", binding=binding),
            provider_key,
        )
        await svc.register_ipfs_rental_token(
            {
                "access_key": "ak_" + job_id,
                "access_secret": "secret_" + job_id,
                "rental_id": job_id,
                "cid": "QmWorker",
                "buyer_address": BUYER,
                "provider_address": provider_addr,
                "pinned": True,
                "signer_address": provider_addr,
                "chain_id": chain_id,
                "issued_at": issued_at,
                "signature": signature,
            }
        )

    tokens = await _tokens_for(job_id)
    assert len(tokens) == 1, f"the CLI upsert duplicated the token: {len(tokens)} rows"


async def test_p7_missing_payload_credentials_generated_server_side() -> None:
    """A rental whose payload carries no access credentials still gets a
    token: the market generates the pair, writes it back to the payload so
    the buyer can read it, and stores only the digest in the token."""
    job_id = "mktjob_5168_p7"
    await _seed_rental(job_id=job_id, with_creds=False)

    await _worker_confirm(job_id)

    tokens = await _tokens_for(job_id)
    assert len(tokens) == 1
    token = tokens[0]
    assert token.access_key, "no access key synthesized"
    async with get_session_context() as s:
        job = await s.get(MarketJob, job_id)
        assert job is not None
        payload = job.payload or {}
        assert payload.get("access_key") == token.access_key, "the buyer cannot read the generated key back"
        assert payload.get("access_secret"), "the buyer cannot read the generated secret back"
        from market_service.services.market_service.shared import is_hashed_secret

        assert is_hashed_secret(token.access_secret or ""), "plaintext secret stored in the token"
        assert token.access_secret != payload.get("access_secret"), "token stores the plaintext, not the digest"


async def test_p9_access_key_collision_regenerates_instead_of_blocking() -> None:
    """A payload access_key already owned by another rental's token is
    compromised-by-copy: the synthesis must regenerate server-side rather
    than roll the victim's delivery attestation back on the constraint."""
    job_id = "mktjob_5168_p9"
    await _seed_rental(job_id=job_id)
    # The colliding token: another rental already owns this job's payload key.
    async with get_session_context() as s:
        now = datetime.now(UTC).replace(tzinfo=None)
        s.add(
            IpfsRentalToken(
                access_key="ak_" + job_id,
                access_secret="x",
                rental_id="mktjob_other",
                cid="QmOther",
                buyer_address=BUYER,
                provider_address=PROVIDER,
                pinned=True,
                status="active",
                created_at=now,
                updated_at=now,
                expires_at=now + timedelta(hours=1),
            )
        )
        await s.commit()

    await _worker_confirm(job_id)

    tokens = await _tokens_for(job_id)
    assert len(tokens) == 1, f"confirmation blocked or token missing: {len(tokens)}"
    token = tokens[0]
    assert token.access_key != "ak_" + job_id, "the colliding key survived"
    async with get_session_context() as s:
        job = await s.get(MarketJob, job_id)
        assert job is not None
        assert (job.payload or {}).get("access_key") == token.access_key, "buyer cannot read the replacement key"
        assert (job.payload or {}).get("provider_confirmed") is True, "the attestation itself was blocked"


async def test_p8_unconfirmed_rental_still_refunds_buyer() -> None:
    """Regression control: a rental nobody confirmed is still unfinished at
    expiry — the buyer is refunded exactly as before the fix."""
    job_id = "mktjob_5168_p8"
    await _seed_rental(job_id=job_id)
    rpc = KeyedFakeRPC()
    rpc.escrow_rows[job_id] = {"job_id": job_id, "state": "locked", "amount": "1.0", "buyer": BUYER, "provider": PROVIDER}

    await _age_out(job_id)

    for _ in range(3):
        await _job_sweeper(rpc).sweep_once()
        await _reage(job_id)

    assert rpc.refunded == [job_id], f"the unconfirmed rental must refund the buyer: refunded={rpc.refunded}"
    assert rpc.released == []
