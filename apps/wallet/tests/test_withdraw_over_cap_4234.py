"""Pins for AUDIT-WALLET-WITHDRAW-OVER-CAP-PARKED-FOREVER-1 (#4234).

A withdrawal priced above ``BRIDGE_WITHDRAW_MAX_ETH_PER_TX`` can never
release — the cap compares a fixed amount against a fixed ceiling — but
the release gate only parked it 'insufficient_reserve', where the
pending-release drain retried it every poll forever: no refund, no
admin command, hand-edit recovery only.

The fix has two halves:

- ``/withdraw/estimate`` and ``/withdraw/build`` refuse an over-cap
  quote up front (400), like the sell lane's quote cap.
- The pending-release drain gives over-per-tx rows a terminal path:
  ``_refund_over_per_tx_cap`` refunds the AIT (the cap gate runs before
  any release intent is persisted, so nothing was broadcast). A row
  with a recorded release intent is left for the outcome passes — a
  release may have gone out and auto-refunding could double-pay.
"""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path

import pytest
from eth_utils import to_checksum_address
from fastapi import FastAPI
from fastapi.testclient import TestClient

import wallet_app.bridge.bridge_routes as br
from wallet_app.bridge import bridge_db, bridge_withdraw_monitor as wdm
from wallet_app.bridge.bridge_db import init_db, insert_withdrawal

OVER_CAP_ETH = Decimal("0.5")  # default cap is 0.05
UNDER_CAP_ETH = Decimal("0.01")

HASH = "0x" + "11" * 32
SENDER = "0x" + "22" * 20


def _bridge_db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    db = tmp_path / "bridge_deposits.db"
    monkeypatch.setattr("wallet_app.bridge.bridge_db.DB_PATH", str(db))
    init_db()
    return db


def _no_exchange_db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("EXCHANGE_DATABASE_URL", f"sqlite:///{tmp_path}/absent/exchange.db")


def _withdrawal(amount_eth: Decimal, status: str = "insufficient_reserve") -> None:
    insert_withdrawal(
        ait_tx_hash=HASH,
        from_address=SENDER,
        eth_address="0x" + "33" * 20,
        amount_ait=Decimal("10"),
        fee_ait=Decimal("0.05"),
        net_ait=Decimal("9.95"),
        amount_eth=amount_eth,
        status=status,
    )


class TestOverCapTerminalRefund:
    """Headline: an over-per-tx row must be refunded, not re-driven."""

    @pytest.mark.asyncio
    async def test_over_per_tx_row_is_refunded_not_retried(self, tmp_path, monkeypatch):
        _bridge_db(tmp_path, monkeypatch)
        _no_exchange_db(tmp_path, monkeypatch)
        _withdrawal(OVER_CAP_ETH, status="insufficient_reserve")

        releases = []
        refunds = []

        async def fake_release(*args, **kwargs):
            releases.append((args, kwargs))
            raise wdm.ReserveQueuedError("over cap")

        async def fake_refund(ait_tx_hash, user, gross_ait, reason, *, expected_statuses=None, chain_probe=None):
            refunds.append((ait_tx_hash, user, gross_ait, reason, expected_statuses))
            bridge_db.update_withdrawal_status(ait_tx_hash, "refunded", error=reason, expected_statuses=expected_statuses)

        monkeypatch.setattr(wdm, "_release_eth_for_withdrawal", fake_release)
        monkeypatch.setattr(wdm, "_refund_withdrawal", fake_refund)

        out = await wdm._drain_pending_releases()

        assert out == {"released": 0, "refunded": 1, "still_waiting": 0}
        assert releases == []  # the release lane is never touched
        assert len(refunds) == 1
        ait_tx_hash, user, gross_ait, reason, expected = refunds[0]
        assert ait_tx_hash == HASH
        assert user == SENDER
        assert gross_ait == Decimal("10")
        assert expected == {"insufficient_reserve"}
        assert "BRIDGE_WITHDRAW_MAX_ETH_PER_TX" in reason
        row = bridge_db.get_withdrawal_by_ait_tx_hash(HASH)
        assert row["status"] == "refunded"

    @pytest.mark.asyncio
    async def test_pending_over_cap_row_also_refunded(self, tmp_path, monkeypatch):
        """A crash-priced 'pending' row over the cap takes the same path."""
        _bridge_db(tmp_path, monkeypatch)
        _no_exchange_db(tmp_path, monkeypatch)
        _withdrawal(OVER_CAP_ETH, status="pending")

        refunds = []

        async def fake_refund(ait_tx_hash, user, gross_ait, reason, *, expected_statuses=None, chain_probe=None):
            refunds.append(expected_statuses)
            bridge_db.update_withdrawal_status(ait_tx_hash, "refunded", error=reason, expected_statuses=expected_statuses)

        monkeypatch.setattr(wdm, "_refund_withdrawal", fake_refund)

        out = await wdm._drain_pending_releases()
        assert out["refunded"] == 1
        assert refunds == [{"pending"}]
        assert bridge_db.get_withdrawal_by_ait_tx_hash(HASH)["status"] == "refunded"

    @pytest.mark.asyncio
    async def test_recorded_release_intent_blocks_auto_refund(self, tmp_path, monkeypatch):
        """A persisted release intent means a release may have gone out —
        auto-refunding could double-pay, so the row stays for review."""
        _bridge_db(tmp_path, monkeypatch)
        _no_exchange_db(tmp_path, monkeypatch)
        _withdrawal(OVER_CAP_ETH)

        refunds = []

        async def fake_refund(*args, **kwargs):
            refunds.append(args)

        monkeypatch.setattr(wdm, "_withdrawal_release_intent_recorded", lambda _h: True)
        monkeypatch.setattr(wdm, "_refund_withdrawal", fake_refund)

        out = await wdm._drain_pending_releases()
        assert out == {"released": 0, "refunded": 0, "still_waiting": 1}
        assert refunds == []
        assert bridge_db.get_withdrawal_by_ait_tx_hash(HASH)["status"] == "insufficient_reserve"

    @pytest.mark.asyncio
    async def test_under_cap_row_still_retries_release(self, tmp_path, monkeypatch):
        """Guard: only the per-tx cap is permanent — under-cap rows keep
        the ordinary re-drive path (day-cap/float recover on their own)."""
        _bridge_db(tmp_path, monkeypatch)
        _no_exchange_db(tmp_path, monkeypatch)
        _withdrawal(UNDER_CAP_ETH, status="pending")

        released = []
        refunds = []

        async def fake_release(withdrawal_id, ait_tx_hash, eth_address, amount_eth, **kwargs):
            released.append((withdrawal_id, ait_tx_hash, amount_eth, kwargs))
            return "0x" + "ab" * 32

        async def fake_refund(*args, **kwargs):
            refunds.append(args)

        monkeypatch.setattr(wdm, "_release_eth_for_withdrawal", fake_release)
        monkeypatch.setattr(wdm, "_refund_withdrawal", fake_refund)

        out = await wdm._drain_pending_releases()
        assert out == {"released": 1, "refunded": 0, "still_waiting": 0}
        assert len(released) == 1 and released[0][2] == UNDER_CAP_ETH
        assert refunds == []


class TestRouteCapGate:
    """estimate/build refuse an over-cap quote before it can ledger."""

    @pytest.fixture
    def client(self, tmp_path, monkeypatch):
        # #5010: the routes refuse while the lane is off — these caps are
        # lane-on behavior.
        monkeypatch.setenv("BRIDGE_ENABLED", "true")
        monkeypatch.setenv("BRIDGE_WITHDRAW_ENABLED", "true")
        db = tmp_path / "bridge.db"
        monkeypatch.setattr("wallet_app.bridge.bridge_db.DB_PATH", str(db))
        init_db()
        app = FastAPI()
        app.include_router(br.router)
        return TestClient(app, raise_server_exceptions=False)

    def _stub_price(self, monkeypatch, amount_eth: Decimal):
        async def fake_price(_ait_amount):
            return {
                "amount_eth": amount_eth,
                "fee_ait": Decimal("0.01"),
                "net_ait": Decimal("9.9"),
                "eth_usd": Decimal("3000"),
                "ait_usd": Decimal("0.5"),
            }

        monkeypatch.setattr(br, "calculate_eth_amount", fake_price)

    def _addr(self, ch: str) -> str:
        return to_checksum_address("0x" + ch * 40)

    def test_estimate_rejects_over_cap_quote(self, client, monkeypatch):
        self._stub_price(monkeypatch, OVER_CAP_ETH)
        resp = client.post(
            "/v1/bridge/withdraw/estimate",
            json={"ait_amount": "10", "eth_address": self._addr("b")},
        )
        assert resp.status_code == 400
        assert "cap" in resp.json()["detail"].lower()

    def test_build_rejects_over_cap_quote(self, client, monkeypatch):
        self._stub_price(monkeypatch, OVER_CAP_ETH)
        resp = client.post(
            "/v1/bridge/withdraw/build",
            json={
                "ait_amount": "10",
                "eth_address": self._addr("b"),
                "from_address": self._addr("c"),
            },
        )
        assert resp.status_code == 400
        assert "cap" in resp.json()["detail"].lower()

    def test_estimate_allows_under_cap_quote(self, client, monkeypatch):
        self._stub_price(monkeypatch, UNDER_CAP_ETH)
        resp = client.post(
            "/v1/bridge/withdraw/estimate",
            json={"ait_amount": "10", "eth_address": self._addr("b")},
        )
        assert resp.status_code == 200
