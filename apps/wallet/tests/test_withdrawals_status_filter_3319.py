"""Pins for #3319 — GET /v1/bridge/withdrawals status filter.

The route used to page eth_withdrawals first (LIMIT/OFFSET over *all*
statuses) and only then filter by ``status`` in Python, so ``?status=pending``
could return an empty page while pending rows sat beyond the newest window —
and ``total`` reported the filtered page length. The fix mirrors #2549 for
deposits (SQL ``WHERE status = ?`` behind a whitelist) plus the auditor's
``COUNT(*)`` for ``total``.
"""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

import pytest

from wallet_app.bridge.bridge_db import init_db, insert_withdrawal


@pytest.fixture
def bridge_db(tmp_path: Path):
    """A fresh bridge DB in a temporary directory (same pattern as test_bridge_db)."""
    db_path = tmp_path / "bridge.db"
    with patch("wallet_app.bridge.bridge_db.DB_PATH", str(db_path)):
        init_db()
        yield str(db_path)


@pytest.fixture
def client(bridge_db):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from wallet_app.bridge.bridge_routes import bridge_router

    app = FastAPI()
    app.include_router(bridge_router)
    return TestClient(app)


def _insert(ait_tx_hash: str, status: str) -> None:
    insert_withdrawal(
        ait_tx_hash=ait_tx_hash,
        from_address="0x1111111111111111111111111111111111111111",
        eth_address="0x2222222222222222222222222222222222222222",
        amount_ait=Decimal("1.0"),
        fee_ait=Decimal("0.005"),
        net_ait=Decimal("0.995"),
        amount_eth=Decimal("0.0001"),
        status=status,
    )


def _seed_mixed_page() -> None:
    """Two oldest rows are 'pending'; three newest rows are 'completed', so
    the first unfiltered page contains no pending row at all."""
    for i in range(2):
        _insert(f"0x{'p' * 62}{i:02x}", "pending")
    for i in range(3):
        _insert(f"0x{'c' * 62}{i:02x}", "completed")


class TestWithdrawalsStatusFilter:
    def test_status_filter_reaches_rows_beyond_first_page(self, client, bridge_db):
        """?status=pending&limit=2 must return the two pending rows even though
        the newest page is entirely 'completed' (#3319 core defect)."""
        _seed_mixed_page()

        resp = client.get("/v1/bridge/withdrawals", params={"status": "pending", "limit": 2})

        assert resp.status_code == 200
        body = resp.json()
        assert body["count"] == 2
        assert {w["status"] for w in body["withdrawals"]} == {"pending"}

    def test_total_is_status_count_not_page_length(self, client, bridge_db):
        """total must count every row matching the filter, not the page."""
        _seed_mixed_page()

        resp = client.get("/v1/bridge/withdrawals", params={"status": "pending", "limit": 1})

        assert resp.status_code == 200
        body = resp.json()
        assert body["count"] == 1
        assert body["total"] == 2

    def test_unfiltered_total_counts_all_rows(self, client, bridge_db):
        """Without ?status=, total is the table count — not len(page)."""
        _seed_mixed_page()

        resp = client.get("/v1/bridge/withdrawals", params={"limit": 2})

        assert resp.status_code == 200
        body = resp.json()
        assert body["count"] == 2
        assert body["total"] == 5

    def test_unknown_status_rejected(self, client, bridge_db):
        """A status outside the lifecycle whitelist is a 422, not an empty 200."""
        resp = client.get("/v1/bridge/withdrawals", params={"status": "not-a-status"})

        assert resp.status_code == 422

    def test_known_statuses_accepted(self, client, bridge_db):
        """Every lifecycle status — including the #3326 'orphaned' verdict —
        is a valid filter and returns 200."""
        from wallet_app.bridge.bridge_db import _WITHDRAWAL_STATUSES

        for status in sorted(_WITHDRAWAL_STATUSES):
            resp = client.get("/v1/bridge/withdrawals", params={"status": status})
            assert resp.status_code == 200, status
            assert resp.json()["total"] == 0

    def test_unfiltered_pagination_unchanged(self, client, bridge_db):
        """Regression: no status -> same newest-first page slice as before."""
        _seed_mixed_page()

        resp = client.get("/v1/bridge/withdrawals", params={"limit": 2, "offset": 3})

        assert resp.status_code == 200
        body = resp.json()
        assert body["count"] == 2
        # pending rows are oldest here; offset 3 lands on the pending pair.
        assert {w["status"] for w in body["withdrawals"]} == {"pending"}
        assert body["total"] == 5
