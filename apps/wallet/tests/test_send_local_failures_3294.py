"""#3294 pins: provably-local /send failures must be definite, not 500/uncertain.

Before the fix ``sign_and_submit_transaction`` looked the wallet up and ran
the spend-policy gate BEFORE the #2868 pre-broadcast try — an unknown
wallet_id raised KeyError and a malformed policy value raised TypeError,
both escaping to the route's generic handler as HTTP 500 with a terminal
'uncertain' Idempotency-Key. Both are now inside the try and return
``{"success": False, "definite": True}``.
"""

from __future__ import annotations

import pytest

from wallet_app.keystore.persistent_service import PersistentKeystoreService

from .conftest import TEST_PASSWORD

RECIPIENT = "0x" + "11" * 20


def test_unknown_wallet_is_a_definite_failure(keystore: PersistentKeystoreService) -> None:
    """Unknown wallet_id used to raise KeyError -> route 500 + uncertain key."""
    result = keystore.sign_and_submit_transaction("nobody", TEST_PASSWORD, RECIPIENT, 10, chain_id="test-chain")

    assert result["success"] is False
    assert result["definite"] is True
    assert "Wallet not found" in result["error"]


def test_spend_policy_rejection_is_definite(keystore: PersistentKeystoreService, monkeypatch: pytest.MonkeyPatch) -> None:
    """Policy gate failures (missing max_amount) are pre-broadcast too."""
    monkeypatch.setenv("AITBC_SPEND_POLICY_ENFORCE", "1")
    keystore.create_wallet("alice", TEST_PASSWORD)

    result = keystore.sign_and_submit_transaction(
        "alice", TEST_PASSWORD, RECIPIENT, 10, chain_id="test-chain", payload={"op": "wallet.execute"}
    )

    assert result["success"] is False
    assert result["definite"] is True
    assert "max_amount" in result["error"]


def test_malformed_max_amount_is_definite_not_500(
    keystore: PersistentKeystoreService, monkeypatch: pytest.MonkeyPatch
) -> None:
    """max_amount='abc' raised TypeError via int() -> route 500 + uncertain.
    Now a policy ValueError -> definite failure."""
    monkeypatch.setenv("AITBC_SPEND_POLICY_ENFORCE", "1")
    keystore.create_wallet("alice", TEST_PASSWORD)

    for bad in ("abc", 12.5, True, 0, -3, {"x": 1}):
        result = keystore.sign_and_submit_transaction(
            "alice",
            TEST_PASSWORD,
            RECIPIENT,
            10,
            chain_id="test-chain",
            payload={"op": "wallet.execute", "max_amount": bad},
        )
        assert result["success"] is False, bad
        assert result["definite"] is True, bad
        assert "max_amount" in result["error"], bad


def test_valid_max_amount_still_allows_send(keystore: PersistentKeystoreService, monkeypatch: pytest.MonkeyPatch) -> None:
    """A compliant payload keeps working — digit strings stay accepted."""
    monkeypatch.setenv("AITBC_SPEND_POLICY_ENFORCE", "1")
    keystore.create_wallet("alice", TEST_PASSWORD)

    captured: dict = {}

    def fake_submit(self, tx_data, signature):
        captured["tx"] = tx_data
        return {"success": True, "transaction_hash": "0xabc"}

    monkeypatch.setattr(PersistentKeystoreService, "_submit_transaction_to_chain", fake_submit)
    monkeypatch.setattr(PersistentKeystoreService, "_get_account_nonce", lambda self, addr: 0)
    monkeypatch.setattr(PersistentKeystoreService, "_pending_nonce_floor", lambda self, a, s, c: s)

    result = keystore.sign_and_submit_transaction(
        "alice",
        TEST_PASSWORD,
        RECIPIENT,
        10,
        chain_id="test-chain",
        payload={"op": "wallet.execute", "max_amount": "500"},
    )

    assert result["success"] is True
