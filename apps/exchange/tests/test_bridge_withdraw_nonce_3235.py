"""Pins for AUDIT-EXCHANGE-WITHDRAW-SIGNATURE-NO-CHAIN-NO-NONCE-1 (#3235).

The dormant bridge-withdraw multisig message was
``BRIDGE_WITHDRAW:{eth}:{ait}:{expiry_height}`` — no chain/deployment
binding, no nonce, ``str(Decimal)`` amount (10 vs 10.0 differed), and
hub's ``BRIDGE_MULTISIG_VALIDATORS`` env was never read (threshold 2,
0 signers). A captured quorum was replayable until expiry and valid on
any deployment sharing the signer keys.

Pins:

- the signed message binds chain_id + nonce and canonicalizes the amount
  (``10`` == ``10.0``; a signature for chain A fails on chain B),
- ``nonce`` is required by the claim gate,
- a verified quorum burns its nonce — an identical repost is refused
  409 even while the route stays disabled (replay pin, decisive vs the
  old code which had no nonce concept at all),
- ``BRIDGE_MULTISIG_VALIDATORS`` populates ``bridge_config.signers`` when
  ``BRIDGE_SIGNERS``/``BRIDGE_MULTISIG_SIGNERS`` are unset.
"""

import importlib
import sqlite3
from decimal import Decimal
from unittest.mock import MagicMock, patch

import pytest

from apps.exchange.simple_exchange.config import BridgeConfig
from apps.exchange.simple_exchange.handlers import bridge as bridge_module
from apps.exchange.simple_exchange.handlers.bridge import (
    BridgeMixin,
    _withdraw_message,
)

CHAIN = "ait-test"
NONCE = "wn-001"


def _signer():
    try:
        from eth_keys import keys
    except ImportError as e:
        pytest.skip(f"eth_keys not installed: {e}")
    private = keys.PrivateKey(b"\x07" * 32)
    return private, private.public_key.to_address()


def _cfg(signers, threshold=1):
    return BridgeConfig(
        bridge_eth_address="0x818018F30d8F5FB7AE7a64f25895F15110923748",
        bridge_contract_address="0x24403CCff489D9355A534D34d4F88bC5b3EcF6FA",
        withdraw_enabled=False,
        multisig_threshold=threshold,
        signers=signers,
    )


class _Handler(BridgeMixin):
    pass


# --- message format ---------------------------------------------------------


def test_message_binds_chain_nonce_and_canonical_amount():
    msg = _withdraw_message("0xABC", Decimal("10.0"), 2000, NONCE, CHAIN)
    assert msg == b"BRIDGE_WITHDRAW:ait-test:0xABC:10:2000:wn-001"
    # 10 and 10.0 are the same claim.
    assert _withdraw_message("0xABC", Decimal("10"), 2000, NONCE, CHAIN) == msg
    # Different chain or nonce is a different message.
    assert _withdraw_message("0xABC", Decimal("10"), 2000, NONCE, "ait-other") != msg
    assert _withdraw_message("0xABC", Decimal("10"), 2000, "wn-002", CHAIN) != msg


def test_signature_for_other_chain_fails():
    private, addr = _signer()
    handler = _Handler()
    sig = private.sign_msg(_withdraw_message(addr, Decimal("1"), 2000, NONCE, CHAIN)).to_hex()
    with patch.object(bridge_module, "bridge_config", _cfg((addr,), 1)):
        ok_same, _ = handler._verify_bridge_withdrawal_signatures(addr, Decimal("1"), [{"signature": sig}], 2000, NONCE, CHAIN)
        ok_other, _ = handler._verify_bridge_withdrawal_signatures(
            addr, Decimal("1"), [{"signature": sig}], 2000, NONCE, "ait-other"
        )
        ok_nonce, _ = handler._verify_bridge_withdrawal_signatures(
            addr, Decimal("1"), [{"signature": sig}], 2000, "wn-999", CHAIN
        )
    assert ok_same is True
    assert ok_other is False  # chain binding
    assert ok_nonce is False  # nonce binding


# --- request-level replay ---------------------------------------------------


def _withdraw_handler(body, db_path, head=1000):
    h = MagicMock()
    h.send_json_response = MagicMock()
    h.send_error = MagicMock()
    h._read_json_body = MagicMock(return_value=body)
    h._require_api_key = MagicMock(return_value=True)
    h._chain_head_height = MagicMock(return_value=head)
    for name in ("handle_bridge_withdraw", "_verify_bridge_withdrawal_signatures", "_withdraw_quorum_gate"):
        setattr(h, name, getattr(BridgeMixin, name).__get__(h, BridgeMixin))
    return h


DEST = "0x" + "22" * 20


def _signed_body(private):
    # The signed eth component is the withdrawal DESTINATION, not the signer.
    sig = private.sign_msg(_withdraw_message(DEST, Decimal("1"), 2000, NONCE, CHAIN)).to_hex()
    return {
        "ait_amount": "1",
        "eth_address": DEST,
        "expiry_height": 2000,
        "nonce": NONCE,
        "signatures": [{"signature": sig}],
    }


def _post(h, monkeypatch, db_path, addr):
    monkeypatch.setenv("EXCHANGE_DATABASE_URL", f"sqlite:///{db_path}")
    with (
        patch.object(bridge_module, "mutating_rate_limit_reached", return_value=False),
        patch.object(bridge_module, "bridge_config", _cfg((addr,), 1)),
        patch.object(bridge_module, "_exchange_chain_id", return_value=CHAIN),
    ):
        h.handle_bridge_withdraw()
    return h.send_json_response.call_args


def test_verified_quorum_burns_nonce_replay_409(tmp_path, monkeypatch):
    """First valid claim reaches the disabled gate (503) but spends the
    nonce; the identical repost is refused 409 — decisive vs old code,
    which had no nonce at all."""
    private, addr = _signer()
    db_path = str(tmp_path / "exchange.db")
    body = _signed_body(private)

    call1 = _post(_withdraw_handler(body, db_path), monkeypatch, db_path, addr)
    assert call1[1].get("status") == 503  # disabled — but the nonce was spent

    call2 = _post(_withdraw_handler(body, db_path), monkeypatch, db_path, addr)
    assert call2[1].get("status") == 409
    assert "nonce" in call2[0][0]["error"].lower()

    conn = sqlite3.connect(db_path)
    try:
        rows = conn.execute("SELECT nonce, chain_id FROM bridge_withdraw_nonces").fetchall()
    finally:
        conn.close()
    assert rows == [(NONCE, CHAIN)]


def test_missing_nonce_400(tmp_path, monkeypatch):
    private, addr = _signer()
    body = _signed_body(private)
    body.pop("nonce")
    db_path = str(tmp_path / "exchange.db")
    call = _post(_withdraw_handler(body, db_path), monkeypatch, db_path, addr)
    assert call[1].get("status") == 400
    assert "nonce" in call[0][0]["error"]


# --- signer env alignment ----------------------------------------------------


def test_multisig_validators_env_populates_signers(monkeypatch):
    """hub's blockchain.env names the list BRIDGE_MULTISIG_VALIDATORS — the
    exchange must read it when BRIDGE_SIGNERS is unset (#3235)."""
    monkeypatch.setenv("BRIDGE_MULTISIG_VALIDATORS", "0xAAA,0xBBB")
    monkeypatch.delenv("BRIDGE_SIGNERS", raising=False)
    monkeypatch.delenv("BRIDGE_MULTISIG_SIGNERS", raising=False)
    import apps.exchange.simple_exchange.config as cfg_mod

    reloaded = importlib.reload(cfg_mod)
    try:
        assert reloaded.bridge_config.signers == ("0xAAA", "0xBBB")
    finally:
        monkeypatch.undo()
        importlib.reload(cfg_mod)
