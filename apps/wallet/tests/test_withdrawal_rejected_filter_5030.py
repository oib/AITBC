"""#5030 item-1 pin — rejected withdrawals must be listable.

``_record_rejected_withdrawal`` writes status 'rejected' but the status
was missing from ``_WITHDRAWAL_STATUSES``, so
``GET /v1/bridge/withdrawals?status=rejected`` answered 422 — the exact
rows an operator must find for #5012 were invisible to the API.
"""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

import pytest

from wallet_app.bridge.bridge_db import init_db, insert_withdrawal


@pytest.fixture
def client(tmp_path: Path):
    db_path = tmp_path / "bridge.db"
    with patch("wallet_app.bridge.bridge_db.DB_PATH", str(db_path)):
        init_db()
        insert_withdrawal(
            ait_tx_hash="0x" + "r" * 64,
            from_address="0x1111111111111111111111111111111111111111",
            eth_address="0x2222222222222222222222222222222222222222",
            amount_ait=Decimal("1.0"),
            fee_ait=Decimal("0.005"),
            net_ait=Decimal("0.995"),
            amount_eth=Decimal("0.0001"),
            status="rejected",
        )
        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        from wallet_app.bridge.bridge_routes import bridge_router

        app = FastAPI()
        app.include_router(bridge_router)
        yield TestClient(app)


def test_rejected_status_filter_returns_rows(client):
    """The audit's repro: pre-fix this filter answered 422."""
    resp = client.get("/v1/bridge/withdrawals", params={"status": "rejected"})

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["total"] == 1
    assert body["withdrawals"][0]["status"] == "rejected"


def test_rejected_in_whitelist():
    from wallet_app.bridge.bridge_db import _WITHDRAWAL_STATUSES

    assert "rejected" in _WITHDRAWAL_STATUSES


def test_garbage_status_still_422(client):
    """The whitelist still bites — 'rejected' joins it, nothing else does."""
    resp = client.get("/v1/bridge/withdrawals", params={"status": "not-a-status"})

    assert resp.status_code == 422
