"""#4427 pins: /send must refuse when the nonce view cannot classify.

AUDIT-SWE-WALLET-SEND-NONCE-VIEW-INCOMPLETE-IGNORED-1: the keystore's
``_pending_nonce_floor`` read the node's explicit
``{"success": false, "nonce_view_complete": false, "transactions": []}``
as an empty mempool and signed at the sealed nonce — a higher-fee second
send then evicted the first in-flight send whose caller already saw
success. The floor now returns None on the marker and ``/send`` surfaces
``nonce_unavailable`` → HTTP 503 instead of signing.
"""

from __future__ import annotations

import httpx
import pytest

from wallet_app.keystore.persistent_service import PersistentKeystoreService

from .conftest import TEST_PASSWORD

RECIPIENT = "0x" + "11" * 20


class _Resp:
    def __init__(self, payload, status: int = 200):
        self._payload = payload
        self.status_code = status

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise httpx.HTTPStatusError("err", request=None, response=None)  # type: ignore[arg-type]

    def json(self):
        return self._payload


def _incomplete_view_get(url, *args, **kwargs):
    """The node's 'cannot classify' answer: HTTP 200, success false,
    nonce_view_complete false, empty transactions."""
    if "/rpc/mempool" in url:
        return _Resp({"success": False, "nonce_view_complete": False, "transactions": [], "count": 0})
    return _Resp({"nonce": 7})


def _complete_empty_view_get(url, *args, **kwargs):
    if "/rpc/mempool" in url:
        return _Resp({"success": True, "nonce_view_complete": True, "transactions": [], "count": 0})
    return _Resp({"nonce": 7})


def test_pending_nonce_floor_none_on_incomplete_view(
    keystore: PersistentKeystoreService, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The marker must read as 'cannot tell' (None), never as an empty pool."""
    monkeypatch.setattr(httpx, "get", _incomplete_view_get)
    assert keystore._pending_nonce_floor("0x" + "ab" * 20, 7, "test-chain") is None


def test_send_refuses_without_signature_on_incomplete_view(
    keystore: PersistentKeystoreService, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The headline pin: a stubbed node answering the incomplete view must
    not produce a signature or a broadcast — the result is a definite,
    nonce_unavailable failure the route maps to 503."""
    keystore.create_wallet("walter", TEST_PASSWORD)
    submitted: list = []

    def fake_submit(self, tx_data, signature):
        submitted.append((tx_data, signature))
        return {"success": True, "transaction_hash": "0x" + "aa" * 32}

    monkeypatch.setattr(PersistentKeystoreService, "_submit_transaction_to_chain", fake_submit)
    monkeypatch.setattr(httpx, "get", _incomplete_view_get)
    monkeypatch.setenv("CHAIN_ID", "test-chain")

    result = keystore.sign_and_submit_transaction("walter", TEST_PASSWORD, RECIPIENT, 10)

    assert result["success"] is False
    assert result["nonce_unavailable"] is True
    assert result["definite"] is True
    assert submitted == []


def test_send_still_signs_on_complete_empty_view(keystore: PersistentKeystoreService, monkeypatch: pytest.MonkeyPatch) -> None:
    """Guard: a classifiable empty mempool keeps the #3293 floor working —
    the send signs at the sealed nonce."""
    record = keystore.create_wallet("wanda", TEST_PASSWORD)
    signed: list = []

    def fake_submit(self, tx_data, signature):
        signed.append(tx_data["nonce"])
        return {"success": True, "transaction_hash": "0x" + "bb" * 32}

    monkeypatch.setattr(PersistentKeystoreService, "_submit_transaction_to_chain", fake_submit)
    monkeypatch.setattr(httpx, "get", _complete_empty_view_get)
    monkeypatch.setenv("CHAIN_ID", "test-chain")

    result = keystore.sign_and_submit_transaction("wanda", TEST_PASSWORD, RECIPIENT, 10)

    assert result["success"] is True
    assert signed == [7]
    assert record.public_key


def test_send_probe_exception_also_refuses(keystore: PersistentKeystoreService, monkeypatch: pytest.MonkeyPatch) -> None:
    """A dead mempool probe leaves the floor unknown — same 503 posture,
    never a sealed-nonce guess."""
    keystore.create_wallet("victor", TEST_PASSWORD)

    def exploding_get(url, *args, **kwargs):
        if "/rpc/mempool" in url:
            raise httpx.ConnectError("mempool down")
        return _Resp({"nonce": 7})

    monkeypatch.setattr(httpx, "get", exploding_get)
    monkeypatch.setenv("CHAIN_ID", "test-chain")

    result = keystore.sign_and_submit_transaction("victor", TEST_PASSWORD, RECIPIENT, 10)

    assert result["success"] is False
    assert result["nonce_unavailable"] is True
