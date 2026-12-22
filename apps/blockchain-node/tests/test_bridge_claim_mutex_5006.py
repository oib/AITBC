"""#5006 AUDIT-BR-RELEASE-AFTER-REFUND-1 pins — the first-claim-wins ledger mutex.

A refunded transfer could still be released on the target chain: the confirm
path consulted nothing about refunds, and the refund path never wrote to the
shared ledger — sender and recipient both paid (the finalizer already detects
it after the fact, bridge_transfer_finalizer.py). The fix is the claim mutex
the ledger's terminal ranks already implied:

- server: POST /{transfer_id}/claim is an atomic conditional UPDATE — first
  lane wins, the other 409s; expired claims lapse lazily; terminal writes
  must match the lane holding a live claim; live-claimed rows leave the
  relayer worklist.
- lanes: confirm_transfer and refund_transfer claim before emitting and
  refuse on conflict/unreachable; the refund evidence path treats a live
  release claim as in-flight money movement.
"""

from __future__ import annotations

from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import pytest
from fastapi import HTTPException
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, create_engine, select

from aitbc_chain.config import settings
from aitbc_chain.cross_chain import bridge_ledger
from aitbc_chain.cross_chain.bridge import CrossChainBridge
from aitbc_chain.metadata import chain_metadata
from aitbc_chain.models import Account, CrossChainTransfer, Transaction
from aitbc_chain.rpc.routers.bridge_ledger import (
    LedgerClaimRequest,
    LedgerRegisterRequest,
    LedgerStatusRequest,
    ledger_claim_route,
    ledger_pending_route,
    ledger_read_route,
    ledger_register_route,
    ledger_status_route,
)

SOURCE = "chain-a"
TARGET = "chain-b"
SENDER = "0xclaimsender"
AMOUNT = 3000


@pytest.fixture()
def engine():
    eng = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    chain_metadata.create_all(eng)
    try:
        yield eng
    finally:
        eng.dispose()


@pytest.fixture()
def session(engine):
    with Session(engine) as s:
        yield s


@pytest.fixture(name="ledger_db")
def ledger_db_fixture(session, monkeypatch):
    @contextmanager
    def _fake_scope(chain_id: str = "", **kwargs):
        yield session

    monkeypatch.setattr("aitbc_chain.database.session_scope", _fake_scope)
    return session


def _register_body(tid: str = "0xabc", target: str = TARGET) -> LedgerRegisterRequest:
    return LedgerRegisterRequest(
        transfer_id=tid,
        source_chain=SOURCE,
        target_chain=target,
        sender="0xSENDER",
        recipient="0xRECIPIENT",
        amount=36_000_000,
        asset="native",
        status="pending",
        source_tx_hash=tid,
        lock_time=datetime(2026, 10, 1, tzinfo=UTC),
    )


# --------------------------------------------------------------------------
# server: the claim endpoint contract


class TestClaimEndpoint:
    def test_claim_pending_row_succeeds(self, ledger_db):
        ledger_register_route(None, _register_body())
        result = ledger_claim_route(None, "0xabc", LedgerClaimRequest(kind="refund", tx_hash="0xleg", lease_seconds=300))
        assert result["claimed"] is True
        assert result["transfer"]["claim_kind"] == "refund"
        assert result["transfer"]["claim_tx_hash"] == "0xleg"
        # lifecycle status untouched — the claim is orthogonal
        assert result["transfer"]["status"] == "pending"

    def test_opposite_kind_claim_conflicts(self, ledger_db):
        ledger_register_route(None, _register_body())
        ledger_claim_route(None, "0xabc", LedgerClaimRequest(kind="release", tx_hash="0xr"))
        with pytest.raises(HTTPException) as exc:
            ledger_claim_route(None, "0xabc", LedgerClaimRequest(kind="refund", tx_hash="0xf"))
        assert exc.value.status_code == 409
        detail = exc.value.detail
        assert detail["transfer"]["claim_kind"] == "release"

    def test_same_kind_renewal_extends_lease(self, ledger_db):
        ledger_register_route(None, _register_body())
        first = ledger_claim_route(None, "0xabc", LedgerClaimRequest(kind="refund", tx_hash="0xf", lease_seconds=120))
        renewed = ledger_claim_route(None, "0xabc", LedgerClaimRequest(kind="refund", tx_hash="0xf2", lease_seconds=900))
        assert renewed["claimed"] is True
        assert renewed["transfer"]["claim_tx_hash"] == "0xf2"
        assert renewed["transfer"]["claim_expires_at"] > first["transfer"]["claim_expires_at"]

    def test_terminal_row_cannot_be_claimed(self, ledger_db):
        ledger_register_route(None, _register_body())
        ledger_status_route(None, "0xabc", LedgerStatusRequest(status="refunded"))
        with pytest.raises(HTTPException) as exc:
            ledger_claim_route(None, "0xabc", LedgerClaimRequest(kind="release"))
        assert exc.value.status_code == 409
        assert exc.value.detail["transfer"]["status"] == "refunded"

    def test_confirmed_row_remains_claimable(self, ledger_db):
        ledger_register_route(None, _register_body())
        ledger_status_route(None, "0xabc", LedgerStatusRequest(status="confirmed"))
        result = ledger_claim_route(None, "0xabc", LedgerClaimRequest(kind="refund"))
        assert result["claimed"] is True

    def test_missing_transfer_404(self, ledger_db):
        with pytest.raises(HTTPException) as exc:
            ledger_claim_route(None, "0xnope", LedgerClaimRequest(kind="refund"))
        assert exc.value.status_code == 404

    def test_invalid_kind_400(self, ledger_db):
        ledger_register_route(None, _register_body())
        with pytest.raises(HTTPException) as exc:
            ledger_claim_route(None, "0xabc", LedgerClaimRequest(kind="bogus"))
        assert exc.value.status_code == 400

    def test_expired_claim_lapses_and_is_reclaimable(self, ledger_db, monkeypatch):
        ledger_register_route(None, _register_body())
        ledger_claim_route(None, "0xabc", LedgerClaimRequest(kind="release", lease_seconds=60))
        # force the lease into the past
        record = ledger_db.get(CrossChainTransfer, "0xabc")
        record.claim_expires_at = datetime.now(UTC).replace(tzinfo=None) - timedelta(seconds=1)
        ledger_db.add(record)
        ledger_db.commit()
        # opposite lane can now claim
        result = ledger_claim_route(None, "0xabc", LedgerClaimRequest(kind="refund"))
        assert result["claimed"] is True
        assert result["transfer"]["claim_kind"] == "refund"

    def test_expired_claim_lapses_on_read(self, ledger_db):
        ledger_register_route(None, _register_body())
        ledger_claim_route(None, "0xabc", LedgerClaimRequest(kind="release", lease_seconds=60))
        record = ledger_db.get(CrossChainTransfer, "0xabc")
        record.claim_expires_at = datetime.now(UTC).replace(tzinfo=None) - timedelta(seconds=1)
        ledger_db.add(record)
        ledger_db.commit()
        row = ledger_read_route(None, "0xabc")
        assert row["transfer"]["claim_kind"] is None


class TestClaimTerminalWriteConsistency:
    def test_matching_terminal_write_accepted_and_clears_claim(self, ledger_db):
        ledger_register_route(None, _register_body())
        ledger_claim_route(None, "0xabc", LedgerClaimRequest(kind="release"))
        ledger_status_route(None, "0xabc", LedgerStatusRequest(status="confirmed"))
        result = ledger_status_route(None, "0xabc", LedgerStatusRequest(status="completed"))
        assert result["transfer"]["status"] == "completed"
        assert result["transfer"]["claim_kind"] is None

    def test_contradicting_terminal_write_rejected(self, ledger_db):
        ledger_register_route(None, _register_body())
        ledger_claim_route(None, "0xabc", LedgerClaimRequest(kind="release"))
        with pytest.raises(HTTPException) as exc:
            ledger_status_route(None, "0xabc", LedgerStatusRequest(status="refunded"))
        assert exc.value.status_code == 409
        row = ledger_read_route(None, "0xabc")
        assert row["transfer"]["status"] == "pending"

    def test_failed_rejected_on_refund_claim(self, ledger_db):
        ledger_register_route(None, _register_body())
        ledger_claim_route(None, "0xabc", LedgerClaimRequest(kind="refund"))
        with pytest.raises(HTTPException) as exc:
            ledger_status_route(None, "0xabc", LedgerStatusRequest(status="failed"))
        assert exc.value.status_code == 409

    def test_refund_matching_write_accepted(self, ledger_db):
        ledger_register_route(None, _register_body())
        ledger_claim_route(None, "0xabc", LedgerClaimRequest(kind="refund"))
        result = ledger_status_route(None, "0xabc", LedgerStatusRequest(status="refunded"))
        assert result["transfer"]["status"] == "refunded"
        assert result["transfer"]["claim_kind"] is None

    def test_unclaimed_legacy_rows_unrestricted(self, ledger_db):
        """Mixed-mesh upgrades: no claim -> the monotonic ladder is unchanged."""
        ledger_register_route(None, _register_body())
        result = ledger_status_route(None, "0xabc", LedgerStatusRequest(status="refunded"))
        assert result["transfer"]["status"] == "refunded"


class TestClaimWorklist:
    def test_pending_excludes_live_claims(self, ledger_db):
        ledger_register_route(None, _register_body())
        ledger_claim_route(None, "0xabc", LedgerClaimRequest(kind="refund"))
        pending = ledger_pending_route(None, TARGET)
        assert pending["count"] == 0

    def test_pending_reincludes_after_lapse(self, ledger_db):
        ledger_register_route(None, _register_body())
        ledger_claim_route(None, "0xabc", LedgerClaimRequest(kind="release", lease_seconds=60))
        record = ledger_db.get(CrossChainTransfer, "0xabc")
        record.claim_expires_at = datetime.now(UTC).replace(tzinfo=None) - timedelta(seconds=1)
        ledger_db.add(record)
        ledger_db.commit()
        pending = ledger_pending_route(None, TARGET)
        assert pending["count"] == 1


# --------------------------------------------------------------------------
# lanes: claim-before-emission


@pytest.fixture(autouse=True)
def _lane_settings():
    with (
        patch("aitbc_chain.config.settings.supported_chains", f"{SOURCE},{TARGET}"),
        patch("aitbc_chain.config.settings.block_scoped_preregistered_transactions", False),
    ):
        yield


@pytest.fixture()
def bridge(engine):
    return CrossChainBridge(lambda: Session(engine))


def _seed_sender(engine) -> None:
    with Session(engine) as session:
        session.add(Account(chain_id=SOURCE, address=SENDER, balance=AMOUNT * 4, nonce=0))
        session.commit()


def _lock_transfer(bridge: CrossChainBridge, engine, *, status: str = "pending", age_seconds: int = 0) -> str:
    transfer = bridge.initiate_transfer(
        source_chain=SOURCE,
        target_chain=TARGET,
        sender=SENDER,
        recipient="0xrecipient",
        amount=AMOUNT,
    )
    stamped = datetime.now(UTC) - timedelta(seconds=age_seconds)
    with Session(engine) as session:
        tx = session.exec(select(Transaction).where(Transaction.tx_hash == transfer.transfer_id)).one()
        tx.block_height = 1
        record = session.get(CrossChainTransfer, transfer.transfer_id)
        assert record is not None
        record.status = status
        record.lock_time = stamped
        record.confirm_time = stamped if status == "confirmed" else None
        session.add(tx)
        session.add(record)
        session.commit()
    return transfer.transfer_id


class TestRefundLaneClaims:
    def test_refund_refused_on_claim_conflict(self, bridge, engine, monkeypatch):
        """The double-pay repro: a release-claimed transfer must not refund."""
        _seed_sender(engine)
        transfer_id = _lock_transfer(bridge, engine, age_seconds=10)
        monkeypatch.setattr(settings, "bridge_ledger_url", "http://ledger.test")
        monkeypatch.setattr(settings, "chain_sync_sources", "")
        monkeypatch.setattr(bridge_ledger, "fetch_transfer_verdict", lambda tid: ("found", {"status": "pending"}))
        monkeypatch.setattr(
            bridge_ledger,
            "claim_transfer",
            lambda tid, kind, **kw: ("conflict", {"claim_kind": "release", "status": "pending"}),
        )
        with patch.object(CrossChainBridge, "_chain_db_ready", return_value=False):
            with pytest.raises(ValueError, match="cannot be refunded"):
                bridge.refund_transfer(transfer_id, SENDER)
        # nothing emitted: no BRIDGE_REFUND row anywhere
        with Session(engine) as session:
            refunds = session.exec(select(Transaction).where(Transaction.type == "BRIDGE_REFUND")).all()
            assert refunds == []
            record = session.get(CrossChainTransfer, transfer_id)
            assert record.status != "refunded"

    def test_refund_refused_when_ledger_unreachable(self, bridge, engine, monkeypatch):
        _seed_sender(engine)
        transfer_id = _lock_transfer(bridge, engine, age_seconds=10)
        monkeypatch.setattr(settings, "bridge_ledger_url", "http://ledger.test")
        monkeypatch.setattr(settings, "chain_sync_sources", "")
        monkeypatch.setattr(bridge_ledger, "fetch_transfer_verdict", lambda tid: ("found", {"status": "pending"}))
        monkeypatch.setattr(bridge_ledger, "claim_transfer", lambda tid, kind, **kw: ("unreachable", None))
        with patch.object(CrossChainBridge, "_chain_db_ready", return_value=False):
            with pytest.raises(ValueError, match="fail-closed"):
                bridge.refund_transfer(transfer_id, SENDER)
        with Session(engine) as session:
            record = session.get(CrossChainTransfer, transfer_id)
            assert record.status != "refunded"

    def test_refund_proceeds_when_claimed(self, bridge, engine, monkeypatch):
        _seed_sender(engine)
        transfer_id = _lock_transfer(bridge, engine, age_seconds=10)
        monkeypatch.setattr(settings, "bridge_ledger_url", "http://ledger.test")
        monkeypatch.setattr(settings, "chain_sync_sources", "")
        monkeypatch.setattr(bridge_ledger, "fetch_transfer_verdict", lambda tid: ("found", {"status": "pending"}))
        monkeypatch.setattr(bridge_ledger, "claim_transfer", lambda tid, kind, **kw: ("claimed", {"status": "pending"}))
        with patch.object(CrossChainBridge, "_chain_db_ready", return_value=False):
            transfer = bridge.refund_transfer(transfer_id, SENDER)
        assert transfer.status.value == "refunded"

    def test_refund_legacy_when_unconfigured(self, bridge, engine, monkeypatch):
        """No BRIDGE_LEDGER_URL: pre-ledger behaviour unchanged."""
        _seed_sender(engine)
        transfer_id = _lock_transfer(bridge, engine, age_seconds=10)
        monkeypatch.setattr(settings, "bridge_ledger_url", "")
        monkeypatch.setattr(settings, "chain_sync_sources", "")
        monkeypatch.setattr(bridge_ledger, "claim_transfer", lambda tid, kind, **kw: ("unconfigured", None))
        with patch.object(CrossChainBridge, "_chain_db_ready", return_value=False):
            transfer = bridge.refund_transfer(transfer_id, SENDER)
        assert transfer.status.value == "refunded"

    def test_refund_evidence_refuses_live_release_claim(self, bridge, engine, monkeypatch):
        """The ledger row carrying a live release claim is in-flight money
        movement — the refund refuses before any sealed evidence exists."""
        _seed_sender(engine)
        transfer_id = _lock_transfer(bridge, engine, age_seconds=10)
        monkeypatch.setattr(settings, "bridge_ledger_url", "http://ledger.test")
        monkeypatch.setattr(settings, "chain_sync_sources", "")
        monkeypatch.setattr(
            bridge_ledger,
            "fetch_transfer_verdict",
            lambda tid: ("found", {"status": "pending", "claim_kind": "release"}),
        )
        with patch.object(CrossChainBridge, "_chain_db_ready", return_value=False):
            with pytest.raises(ValueError, match="claimed for release"):
                bridge.refund_transfer(transfer_id, SENDER)


class TestConfirmLaneClaims:
    def _seed_confirm_record(self, engine, transfer_id: str) -> None:
        with Session(engine) as session:
            session.add(
                CrossChainTransfer(
                    transfer_id=transfer_id,
                    source_chain=SOURCE,
                    target_chain=TARGET,
                    sender=SENDER,
                    recipient="0xrecipient",
                    amount=AMOUNT,
                    asset="native",
                    status="pending",
                    source_tx_hash=transfer_id,
                )
            )
            session.add(Account(chain_id=TARGET, address="0xrecipient", balance=0, nonce=0))
            session.commit()

    def _confirm(self, bridge, transfer_id: str):
        return bridge.confirm_transfer(transfer_id, {"target_chain": TARGET, "transfer_id": transfer_id})

    def test_confirm_refused_on_claim_conflict(self, bridge, engine, monkeypatch):
        """The row's exact repro direction: a refund-claimed transfer must not release."""
        transfer_id = "0x" + "ab" * 32
        self._seed_confirm_record(engine, transfer_id)
        monkeypatch.setattr(settings, "bridge_ledger_url", "http://ledger.test")
        monkeypatch.setattr(
            bridge_ledger,
            "claim_transfer",
            lambda tid, kind, **kw: ("conflict", {"claim_kind": "refund", "status": "pending"}),
        )
        with patch.object(CrossChainBridge, "_validate_proof", return_value=True):
            with pytest.raises(ValueError, match="cannot be released"):
                self._confirm(bridge, transfer_id)
        # nothing emitted: recipient not credited, row not confirmed
        with Session(engine) as session:
            account = session.get(Account, (TARGET, "0xrecipient"))
            assert account.balance == 0
            record = session.get(CrossChainTransfer, transfer_id)
            assert record.status == "pending"

    def test_confirm_refused_when_ledger_unreachable(self, bridge, engine, monkeypatch):
        transfer_id = "0x" + "cd" * 32
        self._seed_confirm_record(engine, transfer_id)
        monkeypatch.setattr(settings, "bridge_ledger_url", "http://ledger.test")
        monkeypatch.setattr(bridge_ledger, "claim_transfer", lambda tid, kind, **kw: ("unreachable", None))
        with patch.object(CrossChainBridge, "_validate_proof", return_value=True):
            with pytest.raises(ValueError, match="fail-closed"):
                self._confirm(bridge, transfer_id)
        with Session(engine) as session:
            record = session.get(CrossChainTransfer, transfer_id)
            assert record.status == "pending"

    def test_confirm_emits_only_after_claim(self, bridge, engine, monkeypatch):
        """Happy path ordering: the claim happens, then the emission runs."""
        transfer_id = "0x" + "ef" * 32
        self._seed_confirm_record(engine, transfer_id)
        monkeypatch.setattr(settings, "bridge_ledger_url", "http://ledger.test")
        calls: list[str] = []

        def _claim(tid, kind, **kw):
            calls.append(f"claim:{kind}")
            return "claimed", {"status": "pending"}

        monkeypatch.setattr(bridge_ledger, "claim_transfer", _claim)
        emitted: list[str] = []
        with (
            patch.object(CrossChainBridge, "_validate_proof", return_value=True),
            patch.object(CrossChainBridge, "_apply_legacy_release_row", lambda self, *a, **k: emitted.append("apply")),
            patch.object(CrossChainBridge, "_submit_release_mempool_credit", lambda self, *a, **k: emitted.append("submit")),
        ):
            bridge.confirm_transfer(transfer_id, {"target_chain": TARGET, "transfer_id": transfer_id})
        assert calls == ["claim:release"]
        assert emitted == ["apply", "submit"]
