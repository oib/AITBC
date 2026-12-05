"""#4215 route pin — POST /v1/exchange/deposits/{id}/tx-hash records the mint hash early.

The CLI's manual ``mint-ait`` lane submits the treasury TRANSFER and then
waits for it to seal before ``/complete`` — a crash in that window used to
leave a verified row with ``ait_tx_hash`` NULL, forcing the resume to
re-derive the payment from chain history. The route records the hash while
the row is still 'verified'; ``/complete`` keeps its own write and the
status flip.
"""

from decimal import Decimal
from unittest.mock import patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from wallet_app.bridge.bridge_db import get_deposit_by_id, init_db, insert_deposit, update_deposit_status
from wallet_app.bridge.bridge_routes import exchange_router
from wallet_app.settings import settings

_TEST_KEY = "record-txhash-test-key"
_TX_HASH = "0x" + "cd" * 32


@pytest.fixture
def client(tmp_path, monkeypatch):
    path = str(tmp_path / "bridge.db")
    with patch("wallet_app.bridge.bridge_db.DB_PATH", path):
        init_db()
        monkeypatch.setattr(settings, "api_key", _TEST_KEY, raising=False)
        monkeypatch.setattr(settings, "auth_enabled", True, raising=False)
        app = FastAPI()
        app.include_router(exchange_router)
        yield TestClient(app)


def _verified_deposit() -> str:
    deposit_id = insert_deposit("0xeth1", "0xfrom", Decimal("0.1"), Decimal("100"), recipient="0x" + "c" * 40)
    assert update_deposit_status(deposit_id, "verified", expected_statuses={"pending"})
    return deposit_id


def _record(client, deposit_id, body=None):
    kwargs = {"headers": {"X-Api-Key": _TEST_KEY}}
    if body is not None:
        kwargs["json"] = body
    return client.post(f"/v1/exchange/deposits/{deposit_id}/tx-hash", **kwargs)


def test_record_tx_hash_on_verified_row(client):
    deposit_id = _verified_deposit()
    resp = _record(client, deposit_id, {"tx_hash": _TX_HASH})
    assert resp.status_code == 200
    row = get_deposit_by_id(deposit_id)
    # The hash lands while the status stays 'verified' — /complete flips it.
    assert row["status"] == "verified"
    assert row["ait_tx_hash"] == _TX_HASH


def test_record_tx_hash_requires_verified(client):
    deposit_id = insert_deposit("0xeth2", "0xfrom", Decimal("0.1"), Decimal("100"))
    resp = _record(client, deposit_id, {"tx_hash": _TX_HASH})
    assert resp.status_code == 400
    assert get_deposit_by_id(deposit_id)["ait_tx_hash"] is None


def test_record_tx_hash_rejects_malformed(client):
    deposit_id = _verified_deposit()
    resp = _record(client, deposit_id, {"tx_hash": "not-a-hash"})
    assert resp.status_code == 400
    assert get_deposit_by_id(deposit_id)["ait_tx_hash"] is None


def test_record_tx_hash_unknown_deposit_404(client):
    resp = _record(client, "dep-nope", {"tx_hash": _TX_HASH})
    assert resp.status_code == 404


def test_record_tx_hash_requires_admin_key(client):
    deposit_id = _verified_deposit()
    resp = client.post(f"/v1/exchange/deposits/{deposit_id}/tx-hash", json={"tx_hash": _TX_HASH})
    assert resp.status_code in (401, 403)
    assert get_deposit_by_id(deposit_id)["ait_tx_hash"] is None
