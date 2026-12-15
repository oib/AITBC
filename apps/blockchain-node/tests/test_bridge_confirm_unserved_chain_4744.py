"""#4744 BRIDGE-CONFIRM-CHAINDBMISSING-500-1 pins — confirm/lock/proof on a
node that does not hold the target chain store.

``confirm_transfer`` opens ``_session_for(target_chain)`` before it can read
the transfer record, so a node serving only the source chain answered an
unhandled 500 (ChainDbMissingError) to ``POST /rpc/bridge/confirm`` — even
for a transfer that already completed elsewhere. The handler now maps
ChainDbMissingError/ForeignChainDbError to the same 404 "chain not served"
the read endpoints use (#2452), naming the target chain resolved from the
proof or the local record. Sibling handlers with a caller-chosen chain
(``bridge_lock`` source_chain, ``get_bridge_proof`` source_chain,
``register_validator`` chain_id, ``store_block_header`` chain_id) had the
identical gap and get the identical mapping.
"""

from __future__ import annotations

from unittest.mock import Mock

import pytest
from fastapi import HTTPException

import aitbc_chain.cross_chain.bridge as ccb
from aitbc_chain.database import ChainDbMissingError, ForeignChainDbError
from aitbc_chain.rpc import bridge as bridge_rpc

UNSERVED = "aitbc-test-island-1"


class _ChainDbBridge:
    """Bridge stand-in whose chain-scoped calls raise the typed DB errors."""

    def __init__(self, exc: Exception, transfer: object | None = None):
        self._exc = exc
        self._transfer = transfer

    def confirm_transfer(self, transfer_id, proof):
        raise self._exc

    def initiate_transfer(self, **kwargs):
        raise self._exc

    def build_proof(self, *args, **kwargs):
        raise self._exc

    def register_validator(self, **kwargs):
        raise self._exc

    def store_block_header(self, header_data):
        raise self._exc

    def get_transfer(self, transfer_id, chain_id=None):
        return self._transfer


def _use_bridge(monkeypatch, bridge):
    monkeypatch.setattr(ccb, "get_cross_chain_bridge", lambda: bridge)


def _confirm_data(proof=None):
    return {
        "transfer_id": "0xtransfer",
        "proof": {"target_chain": UNSERVED} if proof is None else proof,
        "confirmer": "0xconfirmer",
        "signature": "0xsignature",
    }


def _open_gates(monkeypatch):
    """Bypass the release fence and signature checks — they are not under test."""
    monkeypatch.setattr(bridge_rpc, "_require_release_enabled", lambda: None)
    monkeypatch.setattr(bridge_rpc, "verify_request_signature", lambda *a, **k: True)
    monkeypatch.setattr(bridge_rpc, "require_admin_signature", lambda *a, **k: None)
    monkeypatch.setattr(bridge_rpc, "_verify_lock_signature", lambda *a, **k: None)
    monkeypatch.setattr(bridge_rpc.settings, "bridge_locks_paused", False)


@pytest.mark.parametrize("exc", [ChainDbMissingError("no chain.db"), ForeignChainDbError("foreign chain")])
def test_confirm_unserved_target_chain_404(monkeypatch, exc):
    """The reported repro: confirm on a node without the target store."""
    _open_gates(monkeypatch)
    _use_bridge(monkeypatch, _ChainDbBridge(exc))
    with pytest.raises(HTTPException) as err:
        bridge_rpc.bridge_confirm(request=Mock(), confirm_data=_confirm_data())
    assert err.value.status_code == 404
    assert UNSERVED in err.value.detail
    assert "not served" in err.value.detail


def test_confirm_unserved_chain_named_from_record_when_proof_lacks_target(monkeypatch):
    """Proofs without ``target_chain`` resolve via the local record — the 404
    must name that record's target, not the node's default chain."""
    _open_gates(monkeypatch)
    record = Mock()
    record.target_chain = UNSERVED
    _use_bridge(monkeypatch, _ChainDbBridge(ChainDbMissingError("x"), transfer=record))
    with pytest.raises(HTTPException) as err:
        bridge_rpc.bridge_confirm(request=Mock(), confirm_data=_confirm_data(proof={"lock_tx_hash": "0xlock"}))
    assert err.value.status_code == 404
    assert UNSERVED in err.value.detail


def test_confirm_already_processed_still_400(monkeypatch):
    """The 'already completed' short-circuit on a store-holding node keeps
    its 400 — only the missing-store case becomes a 404."""
    _open_gates(monkeypatch)
    _use_bridge(monkeypatch, _ChainDbBridge(ValueError("Transfer already processed: completed")))
    with pytest.raises(HTTPException) as err:
        bridge_rpc.bridge_confirm(request=Mock(), confirm_data=_confirm_data())
    assert err.value.status_code == 400
    assert "already processed" in err.value.detail


def test_confirm_unrelated_error_still_500(monkeypatch):
    _open_gates(monkeypatch)
    _use_bridge(monkeypatch, _ChainDbBridge(RuntimeError("boom")))
    with pytest.raises(HTTPException) as err:
        bridge_rpc.bridge_confirm(request=Mock(), confirm_data=_confirm_data())
    assert err.value.status_code == 500


@pytest.mark.parametrize("exc", [ChainDbMissingError("no chain.db"), ForeignChainDbError("foreign chain")])
def test_lock_unserved_source_chain_404(monkeypatch, exc):
    _open_gates(monkeypatch)
    _use_bridge(monkeypatch, _ChainDbBridge(exc))
    lock_data = {
        "source_chain": UNSERVED,
        "target_chain": "aitbc-test-1",
        "sender": "0xsender",
        "recipient": "0xrecipient",
        "amount": 1,
        "asset": "native",
        "signature": "0xsignature",
    }
    with pytest.raises(HTTPException) as err:
        bridge_rpc.bridge_lock(request=Mock(), lock_data=lock_data)
    assert err.value.status_code == 404
    assert UNSERVED in err.value.detail


@pytest.mark.parametrize("exc", [ChainDbMissingError("no chain.db"), ForeignChainDbError("foreign chain")])
def test_proof_unserved_source_chain_404(monkeypatch, exc):
    _open_gates(monkeypatch)
    _use_bridge(monkeypatch, _ChainDbBridge(exc))
    with pytest.raises(HTTPException) as err:
        bridge_rpc.get_bridge_proof(request=Mock(), transfer_id="0xtransfer", source_chain=UNSERVED)
    assert err.value.status_code == 404
    assert UNSERVED in err.value.detail


@pytest.mark.parametrize("exc", [ChainDbMissingError("no chain.db"), ForeignChainDbError("foreign chain")])
def test_register_validator_unserved_chain_404(monkeypatch, exc):
    _open_gates(monkeypatch)
    _use_bridge(monkeypatch, _ChainDbBridge(exc))
    reg_data = {
        "chain_id": UNSERVED,
        "address": "0xvalidator",
        "public_key": "0xpub",
        "signature": "0xsignature",
        "admin_address": "0xadmin",
        "admin_signature": "0xadminsig",
    }
    with pytest.raises(HTTPException) as err:
        bridge_rpc.register_validator(request=Mock(), reg_data=reg_data)
    assert err.value.status_code == 404
    assert UNSERVED in err.value.detail


@pytest.mark.parametrize("exc", [ChainDbMissingError("no chain.db"), ForeignChainDbError("foreign chain")])
def test_store_block_header_unserved_chain_404(monkeypatch, exc):
    _open_gates(monkeypatch)
    _use_bridge(monkeypatch, _ChainDbBridge(exc))
    header_data = {
        "chain_id": UNSERVED,
        "height": 1,
        "hash": "0xhash",
        "proposer": "0xproposer",
        "state_root": "0xstate",
        "admin_address": "0xadmin",
        "admin_signature": "0xadminsig",
    }
    with pytest.raises(HTTPException) as err:
        bridge_rpc.store_block_header(request=Mock(), header_data=header_data)
    assert err.value.status_code == 404
    assert UNSERVED in err.value.detail
