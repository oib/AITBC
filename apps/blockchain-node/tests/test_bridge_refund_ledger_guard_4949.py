"""Tests for #4949: refund_transfer must consult the shared bridge ledger.

A source node with no target-chain store and no ``CHAIN_SYNC_SOURCES``
used to refund on time gates alone — while the release had already paid
out on the target chain (double spend, sandbox transfer
``0x52079554…856be0``). The refund path now reads the shared ledger's
tri-state verdict before the remaining evidence: ``completed`` refuses
and reconciles the local row, ``refunded`` mirrors the terminal status
and refuses, ``confirmed`` mirrors status/anchors so the confirmed-row
gates apply, an unreachable ledger fails closed for every status, and
``absent``/``unconfigured``/non-terminal rows fall through to the
documented store-less gates.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import pytest
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, create_engine, select

from aitbc_chain.config import settings
from aitbc_chain.cross_chain import bridge_ledger
from aitbc_chain.cross_chain.bridge import BridgeStatus, CrossChainBridge
from aitbc_chain.metadata import chain_metadata
from aitbc_chain.models import Account, CrossChainTransfer, Transaction

SOURCE = "chain-a"
TARGET = "chain-b"
SENDER = "0xrefundsender"
AMOUNT = 3000

LEDGER_HASH = "0x" + "66" * 32
LEDGER_CONFIRM = "2026-12-14T12:00:00+00:00"


@pytest.fixture(autouse=True)
def _patch_supported_chains():
    with (
        patch("aitbc_chain.config.settings.supported_chains", f"{SOURCE},{TARGET}"),
        patch("aitbc_chain.config.settings.block_scoped_preregistered_transactions", False),
    ):
        yield


@pytest.fixture
def engine():
    eng = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    chain_metadata.create_all(eng)
    yield eng
    chain_metadata.drop_all(eng)
    eng.dispose()


@pytest.fixture
def bridge(engine):
    return CrossChainBridge(lambda: Session(engine))


def _seed(engine) -> None:
    with Session(engine) as session:
        session.add(Account(chain_id=SOURCE, address=SENDER, balance=AMOUNT * 4, nonce=0))
        session.commit()


def _lock_transfer(bridge: CrossChainBridge, engine, *, status: str = "pending", age_seconds: int = 0) -> str:
    """Initiate a transfer, seal its lock tx, and set the row status/age."""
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


def _record(engine, transfer_id: str) -> CrossChainTransfer:
    with Session(engine) as session:
        record = session.get(CrossChainTransfer, transfer_id)
        assert record is not None
        return record


def _storeless_no_sources(monkeypatch, verdict):
    """Patch the bridge as store-less with no sync sources and a ledger verdict."""
    monkeypatch.setattr(settings, "chain_sync_sources", "")
    monkeypatch.setattr(settings, "bridge_ledger_url", "http://ledger.test")
    monkeypatch.setattr(bridge_ledger, "fetch_transfer_verdict", lambda tid: verdict)
    # #5006: the claim mutex is a separate concern with its own pins
    # (test_bridge_claim_mutex_5006); these tests exercise the verdict guard,
    # so the claim is stubbed as acquired. Tests for a refusal verdict never
    # reach the claim — stubbing it is neutral either way.
    monkeypatch.setattr(bridge_ledger, "claim_transfer", lambda tid, kind, **kw: ("claimed", {"status": "pending"}))
    return patch.object(CrossChainBridge, "_chain_db_ready", return_value=False)


def _ledger_row(status: str, **overrides) -> dict:
    row = {
        "transfer_id": "0x" + "11" * 32,
        "status": status,
        "target_tx_hash": LEDGER_HASH,
        "proof_hash": "0x" + "22" * 32,
        "confirm_time": LEDGER_CONFIRM,
    }
    row.update(overrides)
    return row


# --------------------------------------------------------------------------
# done_when: a released transfer refuses on a store-less, source-less node
# --------------------------------------------------------------------------


def test_refund_refused_storeless_ledger_completed(bridge, engine, monkeypatch):
    """The incident repro: pending local row, no target store, no sync
    sources — the shared ledger says completed. The refund must refuse and
    reconcile the local row to the terminal state."""
    _seed(engine)
    tid = _lock_transfer(bridge, engine, status="pending")

    p = _storeless_no_sources(monkeypatch, ("found", _ledger_row("completed")))
    with p, pytest.raises(ValueError, match="already released"):
        bridge.refund_transfer(tid, SENDER)

    record = _record(engine, tid)
    assert record.status == "completed"
    assert record.target_tx_hash == LEDGER_HASH
    assert record.confirm_time is not None


def test_refund_storeless_ledger_completed_beats_remote_clear(bridge, engine, monkeypatch):
    """Ledger terminal state wins over a sync-source peer reporting clear —
    the ledger is consulted first and a released verdict never falls
    through."""
    _seed(engine)
    tid = _lock_transfer(bridge, engine, status="pending")

    monkeypatch.setattr(settings, "chain_sync_sources", f"{TARGET}:https://island.example")
    monkeypatch.setattr(settings, "bridge_ledger_url", "http://ledger.test")
    monkeypatch.setattr(bridge_ledger, "fetch_transfer_verdict", lambda t: ("found", _ledger_row("completed")))

    def _remote_clear(base, target, tid):
        return {"released": False, "status": "pending", "target_tx_hash": None, "confirm_time": None}

    with (
        patch.object(CrossChainBridge, "_chain_db_ready", return_value=False),
        patch.object(CrossChainBridge, "_fetch_remote_release", side_effect=_remote_clear),
        pytest.raises(ValueError, match="already released"),
    ):
        bridge.refund_transfer(tid, SENDER)

    assert _record(engine, tid).status == "completed"


# --------------------------------------------------------------------------
# Fail-closed: an armed-but-unreadable ledger makes status unknowable
# --------------------------------------------------------------------------


def test_refund_refused_storeless_ledger_unreachable_pending(bridge, engine, monkeypatch):
    """pending/locked rows have no finality — but a pending LOCAL row says
    nothing about a release relayed elsewhere. Unreachable ledger =
    unknowable = refuse."""
    _seed(engine)
    tid = _lock_transfer(bridge, engine, status="pending")

    p = _storeless_no_sources(monkeypatch, ("unreachable", None))
    with p, pytest.raises(ValueError, match="unreachable"):
        bridge.refund_transfer(tid, SENDER)

    assert _record(engine, tid).status == "pending"


def test_refund_refused_storeless_ledger_unreachable_confirmed(bridge, engine, monkeypatch):
    _seed(engine)
    tid = _lock_transfer(bridge, engine, status="confirmed", age_seconds=7200)

    p = _storeless_no_sources(monkeypatch, ("unreachable", None))
    with p, pytest.raises(ValueError, match="unreachable"):
        bridge.refund_transfer(tid, SENDER)

    assert _record(engine, tid).status == "confirmed"


# --------------------------------------------------------------------------
# Terminal writeback: the local row cannot be retried into another outcome
# --------------------------------------------------------------------------


def test_refund_refused_storeless_ledger_refunded(bridge, engine, monkeypatch):
    """Ledger says refunded — mirror the terminal status locally and
    refuse, so a retry hits 'cannot be refunded in status refunded'."""
    _seed(engine)
    tid = _lock_transfer(bridge, engine, status="pending")

    p = _storeless_no_sources(monkeypatch, ("found", _ledger_row("refunded")))
    with p, pytest.raises(ValueError, match="already refunded"):
        bridge.refund_transfer(tid, SENDER)

    assert _record(engine, tid).status == "refunded"


def test_refund_storeless_ledger_confirmed_mirrors_and_gates(bridge, engine, monkeypatch):
    """Ledger confirmed = relayed, release in flight. The local row takes
    the confirmed status + anchors so the post-finality age gate — not the
    pending-row time gates — decides."""
    _seed(engine)
    tid = _lock_transfer(bridge, engine, status="pending")
    fresh_confirm = (datetime.now(UTC) - timedelta(seconds=30)).isoformat()

    p = _storeless_no_sources(monkeypatch, ("found", _ledger_row("confirmed", confirm_time=fresh_confirm)))
    with p, pytest.raises(ValueError, match="too recently"):
        bridge.refund_transfer(tid, SENDER)

    record = _record(engine, tid)
    assert record.status == "confirmed"
    assert record.target_tx_hash == LEDGER_HASH
    assert record.confirm_time is not None


def test_refund_storeless_ledger_confirmed_past_age_refunds(bridge, engine, monkeypatch):
    """A ledger-confirmed row older than the post-finality age mirrors the
    local-confirmed semantics: the age gate passes, the store-less liveness
    probe has no mapping, and the refund proceeds."""
    _seed(engine)
    tid = _lock_transfer(bridge, engine, status="pending")
    old_confirm = (datetime.now(UTC) - timedelta(seconds=7200)).isoformat()

    p = _storeless_no_sources(monkeypatch, ("found", _ledger_row("confirmed", confirm_time=old_confirm)))
    with p:
        refunded = bridge.refund_transfer(tid, SENDER)
    assert refunded.status == BridgeStatus.refunded
    assert _record(engine, tid).status == "refunded"


# --------------------------------------------------------------------------
# Non-terminal / absent / unconfigured: the documented store-less gates hold
# --------------------------------------------------------------------------


@pytest.mark.parametrize("ledger_status", ["pending", "locked", "failed"])
def test_refund_allowed_storeless_ledger_non_terminal(bridge, engine, monkeypatch, ledger_status):
    """pending/locked carry no release evidence; failed is the terminal
    'release died, source refundable' state — all fall through to the
    store-less time gates."""
    _seed(engine)
    tid = _lock_transfer(bridge, engine, status="pending")

    p = _storeless_no_sources(monkeypatch, ("found", _ledger_row(ledger_status)))
    with p:
        refunded = bridge.refund_transfer(tid, SENDER)
    assert refunded.status == BridgeStatus.refunded
    assert _record(engine, tid).status == "refunded"


def test_refund_allowed_storeless_ledger_absent(bridge, engine, monkeypatch):
    """A definitive 404 — the ledger never saw the transfer — is not
    'unreachable'; the remaining evidence decides."""
    _seed(engine)
    tid = _lock_transfer(bridge, engine, status="pending")

    p = _storeless_no_sources(monkeypatch, ("absent", None))
    with p:
        refunded = bridge.refund_transfer(tid, SENDER)
    assert refunded.status == BridgeStatus.refunded


def test_refund_storeless_ledger_unconfigured_keeps_time_gates(bridge, engine, monkeypatch):
    """BRIDGE_LEDGER_URL unset = pre-ledger deployment — the documented
    store-less time gates remain (the #2486 residual, unchanged)."""
    _seed(engine)
    tid = _lock_transfer(bridge, engine, status="confirmed", age_seconds=7200)
    monkeypatch.setattr(settings, "chain_sync_sources", "")
    monkeypatch.setattr(settings, "bridge_ledger_url", "")

    with patch.object(CrossChainBridge, "_chain_db_ready", return_value=False):
        refunded = bridge.refund_transfer(tid, SENDER)
    assert refunded.status == BridgeStatus.refunded


def test_refund_storeless_remote_still_consulted_after_ledger(bridge, engine, monkeypatch):
    """A non-terminal ledger row does not end the evidence chain — a
    CHAIN_SYNC_SOURCES peer reporting released still refuses."""
    _seed(engine)
    tid = _lock_transfer(bridge, engine, status="pending")

    monkeypatch.setattr(settings, "chain_sync_sources", f"{TARGET}:https://island.example")
    monkeypatch.setattr(settings, "bridge_ledger_url", "http://ledger.test")
    monkeypatch.setattr(bridge_ledger, "fetch_transfer_verdict", lambda t: ("found", _ledger_row("pending")))

    def _remote_released(base, target, tid):
        return {
            "released": True,
            "status": "completed",
            "target_tx_hash": "0x" + "55" * 32,
            "confirm_time": "2026-12-14T11:00:00+00:00",
        }

    with (
        patch.object(CrossChainBridge, "_chain_db_ready", return_value=False),
        patch.object(CrossChainBridge, "_fetch_remote_release", side_effect=_remote_released),
        pytest.raises(ValueError, match="already released"),
    ):
        bridge.refund_transfer(tid, SENDER)

    assert _record(engine, tid).status == "completed"


# --------------------------------------------------------------------------
# Client contract: fetch_transfer_verdict tri-state
# --------------------------------------------------------------------------


class TestFetchTransferVerdict:
    def test_unconfigured_when_url_unset(self, monkeypatch):
        monkeypatch.setattr(settings, "bridge_ledger_url", "")
        monkeypatch.setattr(
            bridge_ledger, "_request_raw", lambda *a, **k: pytest.fail("_request_raw called with ledger unset")
        )
        assert bridge_ledger.fetch_transfer_verdict("0xtid") == ("unconfigured", None)

    def test_found_on_200_with_row(self, monkeypatch):
        import httpx

        monkeypatch.setattr(settings, "bridge_ledger_url", "http://ledger.test")
        row = {"transfer_id": "0xtid", "status": "completed"}
        monkeypatch.setattr(bridge_ledger, "_request_raw", lambda *a, **k: httpx.Response(200, json={"transfer": row}))
        kind, got = bridge_ledger.fetch_transfer_verdict("0xtid")
        assert kind == "found"
        assert got == row

    def test_absent_on_404(self, monkeypatch):
        import httpx

        monkeypatch.setattr(settings, "bridge_ledger_url", "http://ledger.test")
        monkeypatch.setattr(bridge_ledger, "_request_raw", lambda *a, **k: httpx.Response(404))
        assert bridge_ledger.fetch_transfer_verdict("0xtid") == ("absent", None)

    @pytest.mark.parametrize(
        "response",
        [
            None,  # transport failure — _request_raw returns None
            "status500",
            "badjson",
            "notransfer",
        ],
    )
    def test_unreachable_on_failures(self, monkeypatch, response):
        import httpx

        monkeypatch.setattr(settings, "bridge_ledger_url", "http://ledger.test")

        def _fake(*a, **k):
            if response is None:
                return None
            if response == "status500":
                return httpx.Response(503)
            if response == "badjson":
                return httpx.Response(200, content=b"not-json")
            return httpx.Response(200, json={"other": 1})

        monkeypatch.setattr(bridge_ledger, "_request_raw", _fake)
        assert bridge_ledger.fetch_transfer_verdict("0xtid") == ("unreachable", None)
