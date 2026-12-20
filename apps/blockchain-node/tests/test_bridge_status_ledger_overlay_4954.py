"""#4954 — ``GET /bridge/transfer/{id}`` must not serve a stale local status.

Incident: a transfer relayed and released on the target chain stayed
``pending`` on the source node forever — the shared ledger already said
``completed`` and ``bridge ledger reconcile`` listed the row under
``ledger_ahead`` without repairing it, so ``aitbc bridge status`` read the
stale local row. The row only flipped when a refund attempt reconciled it
(and #4949 then refused the refund as already-released).

Two arms, both pinned here:

- the status route overlays the shared ledger's ``completed`` verdict for
  non-terminal local rows — the same rule ``/cross-chain/bridge/{id}``
  already applies via ``_with_ledger_completion``;
- ``reconcile_bridge_ledger`` repairs ledger-ahead rows in place (see
  ``test_bridge_ledger_outbox_4881.py``).
"""

from __future__ import annotations

from datetime import UTC, datetime
from unittest.mock import patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, create_engine

from aitbc_chain.config import settings
from aitbc_chain.cross_chain.bridge import CrossChainBridge
from aitbc_chain.metadata import chain_metadata
from aitbc_chain.models import CrossChainTransfer
from aitbc_chain.rpc.router import router

HUB, ISLAND = "bc-2", "bc-2-island-1"
TID = "0x0ea68d51a37d25bc5dc2daedffa7b70d548813e629fc3364ad712c7868088ad5"
TARGET_TX = "0x" + "cd" * 32
CONFIRM_TIME = "2026-12-20T10:05:00+00:00"


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setenv("AITBC_ENABLE_RATE_LIMITING", "false")
    monkeypatch.setattr(settings, "supported_chains", f"{HUB},{ISLAND}")
    monkeypatch.setattr(settings, "bridge_supported_chains", f"{HUB},{ISLAND}")


@pytest.fixture
def rpc_engine():
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    chain_metadata.create_all(engine)
    yield engine
    chain_metadata.drop_all(engine)
    engine.dispose()


@pytest.fixture
def client(rpc_engine):
    bridge = CrossChainBridge(lambda: Session(rpc_engine))
    app = FastAPI()
    app.include_router(router)
    with patch("aitbc_chain.cross_chain.bridge.get_cross_chain_bridge", return_value=bridge):
        yield TestClient(app)


def _seed_local(engine, status: str = "pending") -> None:
    with Session(engine) as session:
        session.add(
            CrossChainTransfer(
                transfer_id=TID,
                source_chain=HUB,
                target_chain=ISLAND,
                sender="0xsender",
                recipient="0xrecipient",
                amount=5000,
                asset="native",
                status=status,
                source_tx_hash=TID,
                lock_time=datetime(2026, 12, 20, 10, 0, 0, tzinfo=UTC),
            )
        )
        session.commit()


def _ledger_row(status: str = "completed", **overrides):
    row = {
        "transfer_id": TID,
        "source_chain": HUB,
        "target_chain": ISLAND,
        "sender": "0xsender",
        "recipient": "0xrecipient",
        "amount": 5000,
        "asset": "native",
        "status": status,
        "source_tx_hash": TID,
        "target_tx_hash": TARGET_TX,
        "lock_time": "2026-12-20T10:00:00+00:00",
        "confirm_time": CONFIRM_TIME,
    }
    row.update(overrides)
    return row


def test_status_route_shows_completed_after_remote_release(client, rpc_engine):
    """Done-when repro: local row pending, ledger completed → status reads
    completed with the ledger's release anchors."""
    _seed_local(rpc_engine)
    with patch(
        "aitbc_chain.cross_chain.bridge_ledger.fetch_transfer",
        return_value=_ledger_row(),
    ) as fetch:
        resp = client.get(f"/bridge/transfer/{TID}")
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "completed"
    assert body["target_tx_hash"] == TARGET_TX
    assert body["confirm_time"] is not None
    fetch.assert_called_once_with(TID)


def test_status_alias_route_shows_completed_after_remote_release(client, rpc_engine):
    """``/bridge/status/{id}`` is the same handler — same overlay."""
    _seed_local(rpc_engine)
    with patch("aitbc_chain.cross_chain.bridge_ledger.fetch_transfer", return_value=_ledger_row()):
        resp = client.get(f"/bridge/status/{TID}")
    assert resp.status_code == 200
    assert resp.json()["status"] == "completed"


def test_status_route_keeps_local_pending_when_ledger_pending(client, rpc_engine):
    """A non-terminal ledger verdict never upgrades the read."""
    _seed_local(rpc_engine)
    with patch(
        "aitbc_chain.cross_chain.bridge_ledger.fetch_transfer",
        return_value=_ledger_row(status="confirmed"),
    ):
        resp = client.get(f"/bridge/transfer/{TID}")
    assert resp.status_code == 200
    assert resp.json()["status"] == "pending"


def test_status_route_keeps_local_pending_when_ledger_unreachable(client, rpc_engine):
    """Ledger fetch failure/404 (``None``) leaves the local answer alone —
    the overlay is best-effort, never a new failure mode."""
    _seed_local(rpc_engine)
    with patch("aitbc_chain.cross_chain.bridge_ledger.fetch_transfer", return_value=None):
        resp = client.get(f"/bridge/transfer/{TID}")
    assert resp.status_code == 200
    assert resp.json()["status"] == "pending"


def test_status_route_never_overlays_terminal_local_row(client, rpc_engine):
    """A locally-terminal row is authoritative — the ledger is not even
    consulted (no extra read per terminal status poll)."""
    _seed_local(rpc_engine, status="refunded")
    with patch("aitbc_chain.cross_chain.bridge_ledger.fetch_transfer") as fetch:
        resp = client.get(f"/bridge/transfer/{TID}")
    assert resp.status_code == 200
    assert resp.json()["status"] == "refunded"
    fetch.assert_not_called()


def test_status_route_rejects_ledger_row_for_different_pair(client, rpc_engine):
    """A ledger row naming another chain pair is not this transfer's
    verdict — the local status stands."""
    _seed_local(rpc_engine)
    with patch(
        "aitbc_chain.cross_chain.bridge_ledger.fetch_transfer",
        return_value=_ledger_row(source_chain="bc-9", target_chain="island-9"),
    ):
        resp = client.get(f"/bridge/transfer/{TID}")
    assert resp.status_code == 200
    assert resp.json()["status"] == "pending"


def test_status_route_rejects_completed_without_target_tx(client, rpc_engine):
    """A completed verdict without release evidence cannot prove the
    release — the overlay requires ``target_tx_hash``."""
    _seed_local(rpc_engine)
    with patch(
        "aitbc_chain.cross_chain.bridge_ledger.fetch_transfer",
        return_value=_ledger_row(target_tx_hash=None),
    ):
        resp = client.get(f"/bridge/transfer/{TID}")
    assert resp.status_code == 200
    assert resp.json()["status"] == "pending"


def test_status_route_still_404s_unknown_transfer(client, rpc_engine):
    """No local row + no ledger row → the #4754 path still 404s."""
    with patch("aitbc_chain.cross_chain.bridge_ledger.fetch_transfer", return_value=None):
        resp = client.get(f"/bridge/transfer/{TID}")
    assert resp.status_code == 404
