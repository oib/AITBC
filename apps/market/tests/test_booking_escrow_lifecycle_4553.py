"""#4553 pins: booking/escrow recovery, expiry protection, and completion gating."""

from __future__ import annotations

import sys
import time
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

from aitbc.market.blockchain_rpc import BlockchainRPCClient, ChainProbeInconclusiveError
from market_service.domain.market import Bid, MarketOffer
from market_service.routers import offers as offers_router
from market_service.services.escrow_lifecycle import (
    BID_ESCROW_AWAITING_LOCK,
    BID_ESCROW_CREATED,
    BID_ESCROW_REFUNDED,
    BID_ESCROW_RELEASED,
    BID_ESCROW_UNFUNDED_EXPIRED,
    ESCROW_CHAIN_FUNDED,
    ESCROW_CHAIN_UNKNOWN,
    ESCROW_CHAIN_UNFUNDED,
    bid_escrow_chain_state,
)
from market_service.services.market_job_sweeper import MarketJobSweeper
from market_service.services.market_service import MarketService
from market_service.storage import get_session_context

pytestmark = pytest.mark.asyncio

BUYER = "0x39f4F9e3b08d72F38523adf0a630b00A3B3d4C9D"
PROVIDER = "0x4901B2D95C0dDCbA0A761F95d35dC452844cC296"
SETTLEMENT = "0x1111111111111111111111111111111111111111"


def _uid() -> str:
    return uuid4().hex[:10]


def _chain_id() -> str:
    from aitbc.utils.chain_id import resolve_chain_id
    from market_service.config import settings

    return settings.default_chain_id or resolve_chain_id()


def _proof(private_key: str, route: str) -> dict:
    from aitbc.crypto.crypto import derive_ethereum_address, sign_transaction_data
    from aitbc.market.job_request_signature import jobs_request_message

    address = derive_ethereum_address(private_key)
    chain_id = _chain_id()
    issued_at = int(time.time())
    return {
        "signer_address": address,
        "chain_id": chain_id,
        "issued_at": issued_at,
        "signature": sign_transaction_data(jobs_request_message(address, chain_id, issued_at, route), private_key),
    }


async def _offer(session: AsyncSession) -> MarketOffer:
    offer = MarketOffer(
        id=f"offer4553_{_uid()}",
        provider=PROVIDER,
        capacity=1,
        price=Decimal("1"),
        price_per_hour=None,
        status="available",
        chain_id="ait-testchain",
    )
    session.add(offer)
    await session.commit()
    await session.refresh(offer)
    return offer


def _money_tx(tx_type: str, job_id: str, suffix: str) -> dict:
    return {
        "type": tx_type,
        "tx_hash": f"0x{suffix}",
        "status": "confirmed",
        "block_height": 10,
        "sender": BUYER,
        "recipient": PROVIDER,
        "value": 36_000_000,
        "payload": {"job_id": job_id, "provider": PROVIDER},
    }


def _escrow_release_tx(job_id: str, suffix: str, *, billed: int = 36_000_000, value: int = 35_100_000) -> dict:
    """A realistic full-release leg: net value, signed gross billing in payload."""
    tx = _money_tx("ESCROW_RELEASE", job_id, suffix)
    tx["hash"] = tx["tx_hash"]
    tx["sender"] = SETTLEMENT
    tx["value"] = value
    tx["payload"]["billed"] = billed
    return tx


class _Probe:
    def __init__(self, txs: dict[str, list[dict]] | None = None, pending: dict | None = None, error: bool = False):
        self.txs = txs or {}
        self.pending = pending
        self.error = error

    async def query_transactions(self, transaction_type, job_id=None, limit=5, **_kw):
        if self.error:
            raise RuntimeError("probe unavailable")
        return list(self.txs.get(transaction_type, []))

    async def find_pending_escrow_locks(self, job_id, buyer, *, limit=1000, **_kw):
        if self.error:
            raise RuntimeError("probe unavailable")
        return [self.pending] if self.pending is not None else []

    async def find_pending_escrow_lock(self, job_id, buyer, *, limit=1000, **kw):
        return (await self.find_pending_escrow_locks(job_id, buyer, limit=limit, **kw) or [None])[0]


class _BidStateProbe(_Probe):
    """Per-bid chain-state probe with call recording for scan-selection pins."""

    def __init__(self, states: dict[str, str]):
        super().__init__({})
        self.states = states
        self.lock_calls: list[str] = []
        self.tx_queries: list[tuple[str, str | None]] = []

    async def query_transactions(self, transaction_type, job_id=None, limit=5, **kw):
        self.tx_queries.append((transaction_type, job_id))
        if transaction_type == "ESCROW_REFUND" and self.states.get(job_id) == "refunded":
            return [_money_tx("ESCROW_REFUND", job_id, "refundproof")]
        return []

    async def find_pending_escrow_locks(self, job_id, buyer, *, limit=1000, **kw):
        self.lock_calls.append(job_id)
        if self.states.get(job_id) == "funded":
            return [_money_tx("ESCROW_LOCK", job_id, "pendingproof")]
        return []


async def _booked_bid(session: AsyncSession) -> tuple[MarketService, MarketOffer, Bid]:
    svc = MarketService(session)
    offer = await _offer(session)
    result = await svc.book_offer(offer.id, {"wallet": BUYER, "duration_hours": 1})
    bid = await session.get(Bid, result["bid_id"])
    assert bid is not None
    return svc, offer, bid


async def _delist_after_pin(session: AsyncSession, *offers: MarketOffer) -> None:
    for offer in offers:
        offer.status = "delisted"
        session.add(offer)
    await session.commit()


async def test_pending_lock_probe_refuses_truncated_or_malformed_windows():
    client = BlockchainRPCClient()

    async def evicted_full_window(**_kwargs):
        # Validator reproduction shape: the raw sender window filled the
        # server-side slice but sealed-entry eviction shrank the response.
        # Post-eviction count is short, yet absence is still unproven.
        return {"success": True, "transactions": [], "raw_window_size": 2, "raw_window_truncated": True}

    client.get_mempool = evicted_full_window
    with pytest.raises(ChainProbeInconclusiveError, match="truncated"):
        await client.find_pending_escrow_lock("job-x", BUYER, limit=2)

    async def missing_completeness_metadata(**_kwargs):
        return {"success": True, "transactions": []}

    client.get_mempool = missing_completeness_metadata
    with pytest.raises(ChainProbeInconclusiveError, match="completeness metadata"):
        await client.find_pending_escrow_lock("job-x", BUYER, limit=2)

    async def malformed(**_kwargs):
        return {"success": False, "transactions": []}

    client.get_mempool = malformed
    with pytest.raises(ChainProbeInconclusiveError):
        await client.find_pending_escrow_lock("job-x", BUYER, limit=2)


async def test_pending_lock_probe_accepts_exactly_full_but_proven_complete_window():
    client = BlockchainRPCClient()
    lock = _money_tx("ESCROW_LOCK", "job-x", "complete-window-lock")

    async def complete_window(**_kwargs):
        return {
            "success": True,
            "transactions": [{"type": "TRANSFER", "sender": BUYER}, lock],
            "raw_window_size": 2,
            "raw_window_truncated": False,
        }

    client.get_mempool = complete_window
    found = await client.find_pending_escrow_lock("job-x", BUYER, limit=2)
    assert found is not None
    assert found["tx_hash"] == lock["tx_hash"]


async def test_chain_state_treats_wrong_terms_lock_as_unknown_not_funded_or_absent():
    async with get_session_context() as session:
        _svc, _offer, bid = await _booked_bid(session)
        wrong = _money_tx("ESCROW_LOCK", bid.id, "wrongterms")
        wrong["value"] = 18_000_000
        state = await bid_escrow_chain_state(_Probe({"ESCROW_LOCK": [wrong]}), bid, provider=PROVIDER)
        assert state == ESCROW_CHAIN_UNKNOWN

        valid = _money_tx("ESCROW_LOCK", bid.id, "validlock")
        state = await bid_escrow_chain_state(_Probe({"ESCROW_LOCK": [valid]}), bid, provider=PROVIDER)
        assert state == ESCROW_CHAIN_FUNDED


async def test_chain_probe_rechecks_transaction_type_against_loose_server_rows():
    async with get_session_context() as session:
        _svc, _offer, bid = await _booked_bid(session)
        wrong_type = _money_tx("TRANSFER", bid.id, "wrongtype")
        state = await bid_escrow_chain_state(_Probe({"ESCROW_LOCK": [wrong_type]}), bid, provider=PROVIDER)
        assert state == ESCROW_CHAIN_UNFUNDED


async def test_booking_commit_stamps_create_in_progress_before_chain_outcome():
    async with get_session_context() as session:
        svc = MarketService(session)
        offer = await _offer(session)
        result = await svc.book_offer(
            offer.id,
            {"wallet": BUYER, "duration_hours": 1, "lock_signature": "sig", "lock_nonce": 7},
        )
        bid = await session.get(Bid, result["bid_id"])
        assert bid is not None
        assert bid.escrow_status == "create_in_progress"


async def test_stale_lock_failed_outcome_cannot_overwrite_concurrent_created():
    async with get_session_context() as session1, get_session_context() as session2:
        svc1 = MarketService(session1)
        svc2 = MarketService(session2)
        offer = await _offer(session1)
        result = await svc1.book_offer(offer.id, {"wallet": BUYER, "duration_hours": 1})
        bid_id = result["bid_id"]
        # svc2 reads the pre-create state first, then loses the race exactly
        # like a concurrent retry whose chain call finishes after the winner.
        stale = await svc2.get_bid(bid_id)
        assert stale is not None
        assert stale.escrow_status == BID_ESCROW_AWAITING_LOCK
        await svc1.record_bid_escrow_outcome(bid_id, BID_ESCROW_CREATED, contract_id="contract-winner")
        await svc2.record_bid_escrow_outcome(bid_id, "lock_failed", error="late timeout")
        stored = await session1.get(Bid, bid_id)
        assert stored is not None
        assert stored.escrow_status == BID_ESCROW_CREATED
        assert stored.escrow_contract_id == "contract-winner"
        assert stored.escrow_error is None


async def test_booking_stamps_and_persists_awaiting_buyer_lock():
    from fastapi.testclient import TestClient

    from market_service.main import app

    async with get_session_context() as session:
        offer = await _offer(session)
        offer_id = offer.id
    with TestClient(app) as client:
        response = client.post(f"/v1/market/offers/{offer_id}/book", json={"wallet": BUYER, "duration_hours": 1})
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["escrow_status"] == BID_ESCROW_AWAITING_LOCK
    async with get_session_context() as session:
        bid = await session.get(Bid, body["bid_id"])
        assert bid is not None
        assert bid.escrow_status == BID_ESCROW_AWAITING_LOCK
        assert bid.escrow_contract_id is None
        assert bid.escrow_updated_at is not None


async def test_booking_successful_create_persists_created_contract(monkeypatch):
    from fastapi.testclient import TestClient

    from market_service.main import app

    monkeypatch.setattr(offers_router, "_create_escrow", AsyncMock(return_value=(True, "contract-1")))
    async with get_session_context() as session:
        offer = await _offer(session)
        offer_id = offer.id
    body = {"wallet": BUYER, "duration_hours": 1, "lock_signature": "sig", "lock_nonce": 7}
    with TestClient(app) as client:
        response = client.post(f"/v1/market/offers/{offer_id}/book", json=body)
    assert response.status_code == 200, response.text
    result = response.json()
    assert result["escrow_status"] == BID_ESCROW_CREATED
    async with get_session_context() as session:
        bid = await session.get(Bid, result["bid_id"])
        assert bid is not None
        assert bid.escrow_status == BID_ESCROW_CREATED
        assert bid.escrow_contract_id == "contract-1"
        assert bid.escrow_error is None


async def test_retry_endpoint_creates_escrow_from_authoritative_bid_terms(monkeypatch):
    from fastapi.testclient import TestClient

    from market_service.main import app

    create = AsyncMock(return_value=(True, "contract-retry"))
    monkeypatch.setattr(offers_router, "_create_escrow", create)
    async with get_session_context() as session:
        _svc, _offer_row, bid = await _booked_bid(session)
        bid_id = bid.id
    with TestClient(app) as client:
        response = client.post(
            f"/v1/market/bids/{bid_id}/escrow/retry",
            json={"lock_signature": "sig", "lock_nonce": 7, "provider": "0xbad", "amount": "0.0001"},
        )
    assert response.status_code == 200, response.text
    assert response.json()["escrow_status"] == BID_ESCROW_CREATED
    job_id, buyer, provider, amount, material = create.await_args.args
    assert job_id == bid_id
    assert buyer == BUYER
    assert provider == PROVIDER
    assert amount == Decimal("1")
    assert material == {"lock_signature": "sig", "lock_nonce": 7}
    async with get_session_context() as session:
        stored = await session.get(Bid, bid_id)
        assert stored is not None
        assert stored.escrow_status == BID_ESCROW_CREATED
        assert stored.escrow_contract_id == "contract-retry"


async def test_retry_requires_lock_material(monkeypatch):
    from fastapi.testclient import TestClient

    from market_service.main import app

    create = AsyncMock(return_value=(True, "contract-should-not-run"))
    monkeypatch.setattr(offers_router, "_create_escrow", create)
    async with get_session_context() as session:
        _svc, _offer_row, bid = await _booked_bid(session)
        bid_id = bid.id
    with TestClient(app) as client:
        response = client.post(f"/v1/market/bids/{bid_id}/escrow/retry", json={})
    assert response.status_code == 400, response.text
    assert "lock material is required" in response.json()["error"]
    create.assert_not_awaited()


async def test_retry_endpoint_requires_buyer_signature_for_non_operator(monkeypatch):
    from fastapi.testclient import TestClient

    from market_service import main as market_main
    from market_service.config import settings
    from market_service.main import app

    user_key = "user-key-4553"
    operator_key = "operator-key-4553"
    monkeypatch.setattr(market_main._market_user_key_auth, "expected_key", user_key)
    monkeypatch.setattr(market_main._market_operator_key_auth, "expected_key", operator_key)
    monkeypatch.setattr(market_main._market_user_key_auth, "auth_enabled", True)
    monkeypatch.setattr(market_main._market_operator_key_auth, "auth_enabled", True)
    monkeypatch.setattr(settings, "api_key", user_key)
    monkeypatch.setattr(settings, "operator_api_key", operator_key)
    create = AsyncMock(return_value=(True, "contract-buyer-signed"))
    monkeypatch.setattr(offers_router, "_create_escrow", create)

    buyer_key = "0x" + "66" * 32
    stranger_key = "0x" + "77" * 32
    from aitbc.crypto.crypto import derive_ethereum_address

    buyer_address = derive_ethereum_address(buyer_key)
    async with get_session_context() as session:
        svc = MarketService(session)
        offer = await _offer(session)
        result = await svc.book_offer(offer.id, {"wallet": buyer_address, "duration_hours": 1})
        bid_id = result["bid_id"]
    route = f"/v1/market/bids/{bid_id}/escrow/retry"
    headers = {"X-Api-Key": user_key}
    with TestClient(app) as client:
        stranger_body = {"lock_signature": "sig", "lock_nonce": 7, **_proof(stranger_key, route)}
        refused = client.post(route, json=stranger_body, headers=headers)
        assert refused.status_code == 403, refused.text
        create.assert_not_awaited()

        buyer_body = {"lock_signature": "sig", "lock_nonce": 7, **_proof(buyer_key, route)}
        accepted = client.post(route, json=buyer_body, headers=headers)
        assert accepted.status_code == 200, accepted.text
        assert accepted.json()["escrow_status"] == BID_ESCROW_CREATED
        assert create.await_count == 1


async def test_expired_bid_retry_refuses_to_lock_new_funds_without_chain_lock(monkeypatch):
    from fastapi.testclient import TestClient

    from market_service.main import app

    monkeypatch.setattr(MarketService, "probe_bid_escrow_state", AsyncMock(return_value=ESCROW_CHAIN_UNFUNDED))
    create = AsyncMock(return_value=(True, "contract-should-not-run"))
    monkeypatch.setattr(offers_router, "_create_escrow", create)
    async with get_session_context() as session:
        _svc, _offer_row, bid = await _booked_bid(session)
        bid.status = "expired"
        session.add(bid)
        await session.commit()
        bid_id = bid.id
    with TestClient(app) as client:
        response = client.post(
            f"/v1/market/bids/{bid_id}/escrow/retry",
            json={"lock_signature": "sig", "lock_nonce": 7},
        )
    assert response.status_code == 400, response.text
    assert "without a live escrow lock" in response.json()["error"]
    create.assert_not_awaited()


async def test_expired_bid_retry_is_allowed_only_to_recover_live_lock(monkeypatch):
    from fastapi.testclient import TestClient

    from market_service.main import app

    monkeypatch.setattr(MarketService, "probe_bid_escrow_state", AsyncMock(return_value=ESCROW_CHAIN_FUNDED))
    monkeypatch.setattr(offers_router, "_create_escrow", AsyncMock(return_value=(True, "contract-recovered")))
    async with get_session_context() as session:
        _svc, _offer_row, bid = await _booked_bid(session)
        bid.status = "expired"
        session.add(bid)
        await session.commit()
        bid_id = bid.id
    with TestClient(app) as client:
        response = client.post(
            f"/v1/market/bids/{bid_id}/escrow/retry",
            json={"lock_signature": "sig", "lock_nonce": 7},
        )
    assert response.status_code == 200, response.text
    assert response.json()["bid_status"] == "expired"
    assert response.json()["escrow_status"] == BID_ESCROW_CREATED


async def test_escrow_backed_bid_refuses_direct_payment_completion():
    async with get_session_context() as session:
        svc, _offer_row, bid = await _booked_bid(session)
        tx = {
            "hash": "0xdirect",
            "status": "confirmed",
            "sender": BUYER,
            "recipient": PROVIDER,
            "value": 36_000_000,
            "payload": {"bid_id": bid.id},
        }
        svc._rpc_client.get_transaction = AsyncMock(return_value=tx)
        with pytest.raises(ValueError, match="escrow-backed"):
            await svc.complete_bid(bid.id, "0xdirect")
        await session.refresh(bid)
        assert bid.status == "pending"


async def test_escrow_release_tx_completes_escrow_backed_bid():
    async with get_session_context() as session:
        svc, _offer_row, bid = await _booked_bid(session)
        tx = _escrow_release_tx(bid.id, "release")
        svc._rpc_client.get_transaction = AsyncMock(return_value=tx)
        result = await svc.complete_bid(bid.id, "0xrelease")
        assert result["status"] == "completed"
        await session.refresh(bid)
        assert bid.status == "completed"
        assert bid.escrow_status == BID_ESCROW_RELEASED


async def test_escrow_release_without_billed_gross_cannot_complete_escrow_backed_bid():
    async with get_session_context() as session:
        svc, _offer_row, bid = await _booked_bid(session)
        tx = _escrow_release_tx(bid.id, "unprovenrelease")
        del tx["payload"]["billed"]
        svc._rpc_client.get_transaction = AsyncMock(return_value=tx)
        with pytest.raises(ValueError, match="billed gross"):
            await svc.complete_bid(bid.id, "0xunprovenrelease")
        await session.refresh(bid)
        assert bid.status == "pending"
        assert bid.tx_hash is None


async def test_sweeper_expires_only_provably_unfunded_bid():
    async with get_session_context() as session:
        _svc, offer, bid = await _booked_bid(session)
        bid.expires_at = datetime.now(UTC).replace(tzinfo=None) - timedelta(seconds=1)
        attrs = dict(offer.attributes or {})
        attrs["_reserved_until"] = (datetime.now(UTC) - timedelta(seconds=1)).isoformat()
        offer.attributes = attrs
        session.add_all([bid, offer])
        await session.commit()
        sweeper = MarketJobSweeper(rpc_client=_Probe())
        await sweeper._expire_stale_reservations(session, datetime.now(UTC).replace(tzinfo=None))
        await session.commit()
        await session.refresh(bid)
        await session.refresh(offer)
        assert bid.status == "expired"
        assert offer.status == "available"
        await _delist_after_pin(session, offer)


async def test_sweeper_holds_reservation_while_lock_is_sealed_or_in_flight():
    for probe in (
        _Probe({"ESCROW_LOCK": []}, pending=_money_tx("ESCROW_LOCK", "placeholder", "pendinglock")),
        _Probe({"ESCROW_LOCK": []}),
    ):
        async with get_session_context() as session:
            _svc, offer, bid = await _booked_bid(session)
            if probe.pending is not None:
                probe.pending["payload"]["job_id"] = bid.id
            else:
                probe.txs["ESCROW_LOCK"] = [_money_tx("ESCROW_LOCK", bid.id, "sealedlock")]
            bid.expires_at = datetime.now(UTC).replace(tzinfo=None) - timedelta(seconds=1)
            attrs = dict(offer.attributes or {})
            attrs["_reserved_until"] = (datetime.now(UTC) - timedelta(seconds=1)).isoformat()
            offer.attributes = attrs
            session.add_all([bid, offer])
            await session.commit()
            sweeper = MarketJobSweeper(rpc_client=probe)
            await sweeper._expire_stale_reservations(session, datetime.now(UTC).replace(tzinfo=None))
            await session.commit()
            await session.refresh(bid)
            await session.refresh(offer)
            assert bid.status == "pending"
            assert offer.status == "booked"


async def test_sweeper_defers_expiry_when_chain_probe_is_inconclusive():
    async with get_session_context() as session:
        _svc, offer, bid = await _booked_bid(session)
        bid.expires_at = datetime.now(UTC).replace(tzinfo=None) - timedelta(seconds=1)
        attrs = dict(offer.attributes or {})
        attrs["_reserved_until"] = (datetime.now(UTC) - timedelta(seconds=1)).isoformat()
        offer.attributes = attrs
        session.add_all([bid, offer])
        await session.commit()
        sweeper = MarketJobSweeper(rpc_client=_Probe(error=True))
        await sweeper._expire_stale_reservations(session, datetime.now(UTC).replace(tzinfo=None))
        await session.commit()
        await session.refresh(bid)
        await session.refresh(offer)
        assert bid.status == "pending"
        assert offer.status == "booked"


async def test_two_funded_stale_bids_scan_oldest_first_and_batch_overflow_holds_both_offers():
    """Exact blocker-1 shape: batch_size=1, two funded stale bookings."""
    async with get_session_context() as session:
        _svc, old_offer, old_bid = await _booked_bid(session)
        _svc, new_offer, new_bid = await _booked_bid(session)
        now_naive = datetime.now(UTC).replace(tzinfo=None)
        old_bid.expires_at = now_naive - timedelta(days=2)
        new_bid.expires_at = now_naive - timedelta(seconds=1)
        for offer in (old_offer, new_offer):
            attrs = dict(offer.attributes or {})
            attrs["_reserved_until"] = (now_naive - timedelta(seconds=1)).isoformat()
            offer.attributes = attrs
        session.add_all([old_bid, new_bid, old_offer, new_offer])
        await session.commit()

        probe = _BidStateProbe({old_bid.id: "funded", new_bid.id: "funded"})
        sweeper = MarketJobSweeper(batch_size=1, rpc_client=probe)
        await sweeper._expire_stale_reservations(session, now_naive)
        await session.commit()

        # Oldest-first ordering is load-bearing, and even the funded bid left
        # outside the one-row scan keeps its offer reserved through the
        # batch-independent pending-bid protection query.
        assert probe.lock_calls == [old_bid.id]

        # A permanent funded hold must not occupy the head of every later
        # sweep: the rotating keyset cursor steps past it and reaches the
        # newer row before wrapping. This test file reuses one database, so
        # a bounded drain allows scan artifacts left by earlier pins; each
        # unknown artifact is terminalized by this probe and leaves the scan.
        for step in range(20):
            if new_bid.id in probe.lock_calls:
                break
            await sweeper._expire_stale_reservations(session, now_naive + timedelta(seconds=step + 1))
            await session.commit()
        assert probe.lock_calls[0] == old_bid.id
        assert new_bid.id in probe.lock_calls[1:]

        await session.refresh(old_bid)
        await session.refresh(new_bid)
        await session.refresh(old_offer)
        await session.refresh(new_offer)
        assert old_bid.status == "pending"
        assert new_bid.status == "pending"
        assert old_offer.status == "booked"
        assert new_offer.status == "booked"

        # These intentionally ancient funded holds are scan bait for later
        # tests in the shared test database; retire the rows after pinning
        # the invariant so the next test still selects its own fixture row.
        for bid in (old_bid, new_bid):
            bid.status = "cancelled"
            session.add(bid)
        await session.commit()
        await _delist_after_pin(session, old_offer, new_offer)


async def test_batch_overflow_cannot_release_offer_with_unscanned_pending_bid():
    """batch_size=1 must not make a live pending bid outside the scan batch invisible."""
    async with get_session_context() as session:
        _svc, old_offer, old_bid = await _booked_bid(session)
        _svc, new_offer, new_bid = await _booked_bid(session)
        now_naive = datetime.now(UTC).replace(tzinfo=None)
        old_bid.expires_at = now_naive - timedelta(days=1)
        new_bid.expires_at = now_naive - timedelta(seconds=1)
        for offer in (old_offer, new_offer):
            attrs = dict(offer.attributes or {})
            attrs["_reserved_until"] = (now_naive - timedelta(seconds=1)).isoformat()
            offer.attributes = attrs
        session.add_all([old_bid, new_bid, old_offer, new_offer])
        await session.commit()

        # The oldest row is provably unfunded and expires in the one-row batch.
        # The newer row is funded but is not scanned at all; its pending row
        # itself must still reserve the offer. This is the Validator's batch-
        # overflow release shape with the fixed oldest-first scan order.
        probe = _BidStateProbe({old_bid.id: "unfunded", new_bid.id: "funded"})
        sweeper = MarketJobSweeper(batch_size=1, rpc_client=probe)
        await sweeper._expire_stale_reservations(session, now_naive)
        await session.commit()

        assert probe.lock_calls == [old_bid.id]
        await session.refresh(old_bid)
        await session.refresh(new_bid)
        await session.refresh(old_offer)
        await session.refresh(new_offer)
        assert old_bid.status == "expired"
        assert old_bid.escrow_status == BID_ESCROW_UNFUNDED_EXPIRED
        assert old_offer.status == "available"
        assert new_bid.status == "pending"
        assert new_offer.status == "booked"

        # Retire the deliberately stale fixture rows after the assertion so
        # they cannot crowd the terminal-scan pin in this shared test database.
        for bid in (old_bid, new_bid):
            bid.status = "cancelled"
            session.add(bid)
        await session.commit()
        await _delist_after_pin(session, old_offer, new_offer)


async def test_terminal_unfunded_and_refunded_rows_leave_the_expired_scan():
    async with get_session_context() as session:
        _svc, unfunded_offer, unfunded_bid = await _booked_bid(session)
        _svc, refunded_offer, refunded_bid = await _booked_bid(session)
        now_naive = datetime.now(UTC).replace(tzinfo=None)
        for bid in (unfunded_bid, refunded_bid):
            bid.expires_at = now_naive - timedelta(seconds=1)
        for offer in (unfunded_offer, refunded_offer):
            attrs = dict(offer.attributes or {})
            attrs["_reserved_until"] = (now_naive - timedelta(seconds=1)).isoformat()
            offer.attributes = attrs
        session.add_all([unfunded_bid, refunded_bid, unfunded_offer, refunded_offer])
        await session.commit()

        probe = _BidStateProbe({unfunded_bid.id: "unfunded", refunded_bid.id: "refunded"})
        sweeper = MarketJobSweeper(batch_size=10, rpc_client=probe)
        await sweeper._expire_stale_reservations(session, now_naive)
        await session.commit()
        await session.refresh(unfunded_bid)
        await session.refresh(refunded_bid)
        assert unfunded_bid.status == "expired"
        assert refunded_bid.status == "expired"
        assert unfunded_bid.escrow_status == BID_ESCROW_UNFUNDED_EXPIRED
        assert refunded_bid.escrow_status == BID_ESCROW_REFUNDED
        assert probe.lock_calls.count(unfunded_bid.id) == 1
        assert refunded_bid.id not in probe.lock_calls
        assert sum(1 for _tx_type, job_id in probe.tx_queries if job_id == unfunded_bid.id) == 3
        assert sum(1 for _tx_type, job_id in probe.tx_queries if job_id == refunded_bid.id) == 2

        probe.lock_calls.clear()
        probe.tx_queries.clear()
        await sweeper._expire_stale_reservations(session, now_naive + timedelta(seconds=1))
        await session.commit()
        assert probe.lock_calls == []
        assert probe.tx_queries == []
        await _delist_after_pin(session, unfunded_offer, refunded_offer)


async def test_sweeper_adopts_sealed_escrow_release_as_bid_completion():
    async with get_session_context() as session:
        _svc, offer, bid = await _booked_bid(session)
        bid.expires_at = datetime.now(UTC).replace(tzinfo=None) - timedelta(seconds=1)
        attrs = dict(offer.attributes or {})
        attrs["_reserved_until"] = (datetime.now(UTC) - timedelta(seconds=1)).isoformat()
        offer.attributes = attrs
        session.add_all([bid, offer])
        await session.commit()
        probe = _Probe({"ESCROW_RELEASE": [_escrow_release_tx(bid.id, "releaseadopt")]})
        sweeper = MarketJobSweeper(rpc_client=probe)
        await sweeper._expire_stale_reservations(session, datetime.now(UTC).replace(tzinfo=None))
        await session.commit()
        await session.refresh(bid)
        await session.refresh(offer)
        assert bid.status == "completed"
        assert bid.tx_hash == "0xreleaseadopt"
        assert bid.escrow_status == BID_ESCROW_RELEASED
        assert offer.status == "delisted"


async def test_sweeper_adopts_release_even_after_local_expiry_without_stealing_released_offer():
    async with get_session_context() as session:
        _svc, offer, bid = await _booked_bid(session)
        bid.status = "expired"
        bid.expires_at = datetime.now(UTC).replace(tzinfo=None) - timedelta(minutes=5)
        offer.status = "available"
        session.add_all([bid, offer])
        await session.commit()
        probe = _Probe({"ESCROW_RELEASE": [_escrow_release_tx(bid.id, "laterelease")]})
        sweeper = MarketJobSweeper(rpc_client=probe)
        await sweeper._expire_stale_reservations(session, datetime.now(UTC).replace(tzinfo=None))
        await session.commit()
        await session.refresh(bid)
        await session.refresh(offer)
        assert bid.status == "completed"
        assert bid.tx_hash == "0xlaterelease"
        assert bid.escrow_status == BID_ESCROW_RELEASED
        assert offer.status == "available"
        await _delist_after_pin(session, offer)


async def test_expired_escrow_backed_bid_still_accepts_sealed_release_completion():
    async with get_session_context() as session:
        svc, offer, bid = await _booked_bid(session)
        bid.expires_at = datetime.now(UTC).replace(tzinfo=None) - timedelta(minutes=5)
        offer.status = "available"
        session.add_all([bid, offer])
        await session.commit()
        tx = _escrow_release_tx(bid.id, "lateroute")
        tx["block_height"] = 11
        svc._rpc_client.get_transaction = AsyncMock(return_value=tx)
        result = await svc.complete_bid(bid.id, "0xlateroute")
        assert result["status"] == "completed"
        await session.refresh(bid)
        await session.refresh(offer)
        assert bid.status == "completed"
        assert bid.escrow_status == BID_ESCROW_RELEASED
        assert offer.status == "available"
        await _delist_after_pin(session, offer)


async def test_expired_legacy_bid_refuses_late_direct_payment_completion():
    async with get_session_context() as session:
        svc, _offer, bid = await _booked_bid(session)
        bid.escrow_status = None
        bid.expires_at = datetime.now(UTC).replace(tzinfo=None) - timedelta(minutes=5)
        session.add(bid)
        await session.commit()
        tx = {
            "hash": "0xlatedirect",
            "status": "confirmed",
            "sender": BUYER,
            "recipient": PROVIDER,
            "value": 36_000_000,
            "payload": {"bid_id": bid.id},
        }
        svc._rpc_client.get_transaction = AsyncMock(return_value=tx)
        with pytest.raises(ValueError, match="expired"):
            await svc.complete_bid(bid.id, "0xlatedirect")
        await session.refresh(bid)
        assert bid.status == "expired"


async def test_sweeper_does_not_complete_on_underpaid_release():
    async with get_session_context() as session:
        _svc, offer, bid = await _booked_bid(session)
        bid.expires_at = datetime.now(UTC).replace(tzinfo=None) - timedelta(seconds=1)
        session.add(bid)
        await session.commit()
        underpaid = _escrow_release_tx(bid.id, "underpaid", billed=18_000_000, value=17_550_000)
        probe = _Probe({"ESCROW_RELEASE": [underpaid]})
        sweeper = MarketJobSweeper(rpc_client=probe)
        await sweeper._expire_stale_reservations(session, datetime.now(UTC).replace(tzinfo=None))
        await session.commit()
        await session.refresh(bid)
        await session.refresh(offer)
        assert bid.status == "pending"
        assert bid.tx_hash is None
        assert offer.status == "booked"


async def test_sweeper_does_not_sum_partial_release_legs_into_completion():
    async with get_session_context() as session:
        _svc, _offer, bid = await _booked_bid(session)
        bid.expires_at = datetime.now(UTC).replace(tzinfo=None) - timedelta(seconds=1)
        session.add(bid)
        await session.commit()
        first = _escrow_release_tx(bid.id, "partial1", billed=18_000_000, value=17_550_000)
        second = _escrow_release_tx(bid.id, "partial2", billed=18_000_000, value=17_550_000)
        probe = _Probe({"ESCROW_RELEASE": [first, second]})
        sweeper = MarketJobSweeper(rpc_client=probe)
        await sweeper._expire_stale_reservations(session, datetime.now(UTC).replace(tzinfo=None))
        await session.commit()
        await session.refresh(bid)
        assert bid.status == "pending"
        assert bid.tx_hash is None
        assert bid.escrow_status != BID_ESCROW_RELEASED
