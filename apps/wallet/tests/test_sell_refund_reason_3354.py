"""#3354 AUDIT-WALLET-SELL-REFUND-REASON-LEAKS-ERRORS-ON-CHAIN-1: free-form
error text (exception strings, float-deficit balances, operator requeue
notes) was signed into on-chain escrow refund payloads and returned raw
by the unauthenticated ``/v1/bridge/sell/status`` route.

``next_action``: a fixed reason vocabulary in signed payloads and a
coarse status code (not the raw error) from the public status route.

Pins:

- ``_signed_sweep_reason`` maps every refund trigger phrase to the fixed
  vocabulary and anything unrecognized — exception text, operator notes,
  deficit-laden errors — to the ``"refund"`` fallback;
- an end-to-end refund sweep signs only the token: the exception detail
  appears nowhere in the payload handed to the signer;
- the public status route returns a coarse ``error`` bucket while the
  admin-keyed ``/sell/list`` keeps the raw ledger text.
"""

import json
from decimal import Decimal
from types import SimpleNamespace

import pytest

from wallet_app.bridge import bridge_db
from wallet_app.bridge import sell_escrow_monitor as sellmon
from wallet_app.bridge import sell_escrow_settlement as ses
from wallet_app.bridge.bridge_db import (
    get_sell_lock_by_ait_tx_hash,
    init_db,
    insert_sell_lock,
    update_sell_lock_status,
)
from wallet_app.bridge.bridge_routes_sell import _public_error_code

H = "0x" + "ab" * 32
TREASURY = "0x" + "33" * 40
ESCROW = "0x" + "bb" * 40
SHOP = "0x" + "44" * 40
SECRET = "rpc dial tcp 192.0.2.9:8333: connection refused — escrow float 4.2 AIT"


class TestSignedReasonVocabulary:
    @pytest.mark.parametrize(
        ("reason", "token"),
        [
            ("sell_settle", "sell_settle"),
            ("release deadline passed", "release_deadline"),
            ("release deadline passed while feed stale", "release_deadline"),
            ("orphan lock — no matching quote", "orphan_lock"),
            ("release never reached the chain", "release_unsettled"),
            ("release transaction dropped or reverted", "release_unsettled"),
            ("release failed: TimeoutError", "release_unsettled"),
            ("release failed: " + SECRET, "release_unsettled"),
        ],
    )
    def test_known_reasons_map_to_tokens(self, reason: str, token: str) -> None:
        assert ses._signed_sweep_reason(reason) == token

    @pytest.mark.parametrize(
        "reason",
        [
            "operator:requeue funded it manually",
            "refund; escrow fee float deficit 4.2 AIT (need 10.01, have 5.81)",
            SECRET,
            "whatever the ledger felt like saying",
            "",
        ],
    )
    def test_unknown_reasons_fall_back(self, reason: str) -> None:
        assert ses._signed_sweep_reason(reason) == "refund"


class TestPublicErrorCode:
    @pytest.mark.parametrize(
        ("error", "code"),
        [
            (None, None),
            ("", None),
            ("operator:requeue secret note", "operator"),
            ("release deadline passed; escrow fee float deficit 4.2 AIT (need 10.01, have 5.81)", "fee_float"),
            ("orphan lock — no matching quote — lock 0.005 AIT at/below 0.01 AIT refund sweep fee", "fee_float"),
            ("release deadline passed", "deadline"),
            ("release outcome unverifiable: boom", "unverifiable"),
            ("10.5 ETH exceeds SELL_MAX_ETH_PER_TX=5", "cap"),
            ("daily sell release cap reached", "cap"),
            ("price feed stale at release check", "stale_price"),
            ("escrow sweep blob unlandable after 20 re-broadcasts", "sweep"),
            ("escrow nonce 5 consumed by an unmatched transaction", "sweep"),
            ("no live quote for lock", "unmatched"),
            ("lock sender does not match quote's shop_ait_address", "unmatched"),
            ("release failed: " + SECRET, "release_failed"),
            ("release never reached the chain", "release_failed"),
            ("something entirely novel", "other"),
        ],
    )
    def test_classifier(self, error: str | None, code: str | None) -> None:
        assert _public_error_code(error) == code


@pytest.fixture
def ledger(tmp_path, monkeypatch):
    """Throwaway bridge DB + chain-surface stubs for the sweep path."""
    monkeypatch.setattr(bridge_db, "DB_PATH", str(tmp_path / "bridge.db"))
    init_db()
    monkeypatch.delenv("EXCHANGE_SETTLEMENT_ENABLED", raising=False)

    state = {"payloads": [], "broadcasts": []}

    async def _account_view(address: str):
        return 5, Decimal("1000")

    async def _broadcast(tx):
        state["broadcasts"].append(tx)
        return "0x" + "cc" * 32

    async def _check_inbound(row):
        return "ok", {}

    async def _sign(cfg, to_address, amount_ait, payload_extra, nonce):
        state["payloads"].append(payload_extra)
        return {"type": "TRANSFER", "nonce": nonce, "payload": payload_extra}

    monkeypatch.setattr(sellmon, "_account_view", _account_view)
    monkeypatch.setattr(sellmon, "_broadcast_ait_tx", _broadcast)
    monkeypatch.setattr(ses, "_check_inbound_lock", _check_inbound)
    monkeypatch.setattr(ses, "_sign_escrow_transfer", _sign)

    # #5092: the sweep's outflow-reference scan executes honestly against a
    # legitimately clean chain — nothing was ever swept in these tests, so
    # empty windows are the chain truth, not a stub-out of the scan.
    async def _no_transfers(address):
        return []

    async def _nothing_below(address, before_id):
        return []

    monkeypatch.setattr(ses, "_fetch_transfers_scan", _no_transfers)
    monkeypatch.setattr(ses, "_fetch_escrow_below", _nothing_below)
    return state


def _sell_cfg():
    return SimpleNamespace(escrow_address=ESCROW, treasury_address=TREASURY)


def _refund_pending_row() -> dict:
    insert_sell_lock(
        ait_tx_hash=H,
        shop_ait_address=SHOP,
        amount_ait=Decimal("10"),
        status="released",
        locked_height=900,
    )
    update_sell_lock_status(H, "refund_pending", expected_statuses={"released"})
    row = get_sell_lock_by_ait_tx_hash(H)
    assert row is not None
    return row


class TestSignedPayloadEndToEnd:
    @pytest.mark.asyncio
    async def test_exception_detail_never_reaches_the_wire(self, ledger):
        row = _refund_pending_row()
        await ses._refund_lock(_sell_cfg(), row, f"release failed: {SECRET}")

        assert len(ledger["payloads"]) == 1
        payload = ledger["payloads"][0]
        assert payload["reason"] == "release_unsettled"
        assert payload["sell_ref"] == H
        # The exception text — host, port, balance — is nowhere on chain.
        assert SECRET not in json.dumps(payload)
        assert "192.0.2.9" not in json.dumps(ledger["broadcasts"])
        assert "4.2" not in str(payload["reason"])

    @pytest.mark.asyncio
    async def test_operator_note_never_reaches_the_wire(self, ledger):
        alt = "0x" + "ac" * 32
        insert_sell_lock(
            ait_tx_hash=alt,
            shop_ait_address=SHOP,
            amount_ait=Decimal("10"),
            status="released",
            locked_height=900,
        )
        update_sell_lock_status(alt, "refund_pending", expected_statuses={"released"})
        fresh = get_sell_lock_by_ait_tx_hash(alt)
        assert fresh is not None
        await ses._refund_lock(_sell_cfg(), fresh, "operator:requeue wired the treasury to my wallet")
        assert ledger["payloads"][-1]["reason"] == "refund"
        assert "treasury" not in json.dumps(ledger["payloads"][-1])

    @pytest.mark.asyncio
    async def test_parked_recovery_still_signs_only_the_token(self, ledger):
        # A queued_fee_refund row re-driven via _parked_refund_reason:
        # the recovered text is the pre-mark reason — sanitized at the
        # same boundary.
        _refund_pending_row()
        nasty = f"release failed: {SECRET}; escrow fee float deficit 4.2 AIT (need 10.01, have 5.81)"
        update_sell_lock_status(H, "queued_fee_refund", error=nasty, expected_statuses={"refund_pending"})
        parked = get_sell_lock_by_ait_tx_hash(H)
        assert parked is not None
        await ses._refund_queued_fee_lock(_sell_cfg(), parked)
        assert ledger["payloads"][-1]["reason"] == "release_unsettled"
        assert SECRET not in json.dumps(ledger["payloads"][-1])


class TestPublicStatusRoute:
    @pytest.fixture
    def client(self, ledger, monkeypatch):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        from wallet_app.bridge.bridge_routes import bridge_router
        from wallet_app.deps import require_admin_api_key

        app = FastAPI()
        app.include_router(bridge_router)
        app.dependency_overrides[require_admin_api_key] = lambda: None
        return TestClient(app)

    def test_status_route_returns_coarse_error(self, client):
        insert_sell_lock(
            ait_tx_hash=H,
            shop_ait_address=SHOP,
            amount_ait=Decimal("10"),
            status="refund_pending",
            locked_height=900,
        )
        update_sell_lock_status(H, "refund_pending", error=f"release failed: {SECRET}", expected_statuses={"refund_pending"})

        resp = client.get(f"/v1/bridge/sell/status/{H}")
        assert resp.status_code == 200
        body = resp.json()
        assert body["kind"] == "lock"
        assert body["error"] == "release_failed"
        assert SECRET not in json.dumps(body)
        assert "192.0.2.9" not in json.dumps(body)

    def test_status_route_quote_embedded_lock_is_coarse(self, client):
        from wallet_app.bridge.bridge_db import insert_sell_quote

        quote_id = insert_sell_quote(
            shop_ait_address=SHOP,
            shop_eth_address="0x" + "55" * 40,
            ait_amount=Decimal("10"),
            rate_eth_usd=Decimal("3000"),
            ait_usd=Decimal("0.1"),
            fee_ait=Decimal("0.1"),
            eth_amount=Decimal("0.001"),
            expires_at="2999-01-01T00:00:00+00:00",
        )
        insert_sell_lock(
            ait_tx_hash="0x" + "ad" * 32,
            quote_id=quote_id,
            shop_ait_address=SHOP,
            amount_ait=Decimal("10"),
            status="refund_pending",
            locked_height=900,
        )
        update_sell_lock_status(
            "0x" + "ad" * 32, "refund_pending", error="operator:requeue secret note", expected_statuses={"refund_pending"}
        )

        resp = client.get(f"/v1/bridge/sell/status/{quote_id}")
        assert resp.status_code == 200
        lock = resp.json()["lock"]
        assert lock["error"] == "operator"
        assert "secret note" not in json.dumps(resp.json())

    def test_admin_list_keeps_raw_error(self, client):
        insert_sell_lock(
            ait_tx_hash=H,
            shop_ait_address=SHOP,
            amount_ait=Decimal("10"),
            status="refund_pending",
            locked_height=900,
        )
        update_sell_lock_status(H, "refund_pending", error=f"release failed: {SECRET}", expected_statuses={"refund_pending"})

        resp = client.get("/v1/bridge/sell/list")
        assert resp.status_code == 200
        lock = resp.json()["locks"][0]
        assert lock["error"] == f"release failed: {SECRET}"
