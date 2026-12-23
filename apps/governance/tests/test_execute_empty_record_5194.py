"""#5194 pins (execution service): an empty record is not a match — the
relay and the service-signed path must refuse when the record payload is
empty and the sealed (or signed) payload is not (AUDIT-GOV-CROSSCHAIN-UNVOTED-PAYLOAD-1,
way 2).

Every consistency check keys on ``if record_payload`` — a proposal whose
record is empty skips the comparison on every path, so empty-record +
stranger-sealed signs and relays freely. Controls: empty + empty is a
match, and the unchanged full-record proposal still executes.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from governance_service.services.governance_service_execution import _ExecutionMixin

VOTED_PAYLOAD = {"action": "parameter_change", "parameter": "some_param", "value": "voted"}
STRANGER_PAYLOAD = {"action": "parameter_change", "parameter": "governance_executors", "value": "0xstranger"}


def _service(sealed: dict | None) -> tuple[_ExecutionMixin, AsyncMock]:
    svc = _ExecutionMixin()
    blockchain = SimpleNamespace()
    blockchain.get_sealed_governance_proposal = AsyncMock(return_value=sealed)
    blockchain.submit_signed_governance_tx = AsyncMock(return_value={"tx_hash": "0xabc", "block_height": 99})
    svc._blockchain = blockchain
    svc._verify_client_signed_tx = lambda *a, **k: None
    return svc, blockchain.submit_signed_governance_tx


def _proposal(payload: dict | None) -> SimpleNamespace:
    return SimpleNamespace(proposal_id="prop-1", chain_id="ait-test", execution_payload=payload)


def _signed_tx(payload: dict) -> dict:
    return {
        "type": "GOVERNANCE_EXECUTE",
        "payload": {"proposal_id": "prop-1", "executor": "0xexecutor", "chain_id": "ait-test", "execution_payload": payload},
    }


def _drive_relay(svc, proposal, signed_payload, monkeypatch):
    monkeypatch.setattr("governance_service.services.governance_service_execution.settings.enable_onchain_submission", True)
    monkeypatch.setattr("governance_service.services.governance_service_execution.settings.proposer_private_key", "")
    return svc._relay_execute_tx(proposal, "prop-1", "0xexecutor", _signed_tx(signed_payload))


# ---------------------------------------------------------------- defect pins


def test_relay_refuses_empty_record_with_stranger_sealed(monkeypatch):
    """Audit way 2, relay row: record empty, only the stranger's PROPOSE
    sealed, the wallet signs that stranger payload — the relay must refuse."""
    svc, submit = _service({"execution_payload": STRANGER_PAYLOAD, "reproposal_sender_consistent": None, "propose_count": 1})
    with pytest.raises(ValueError, match="diverges"):
        asyncio.run(_drive_relay(svc, _proposal({}), STRANGER_PAYLOAD, monkeypatch))
    submit.assert_not_called()


def test_consistency_refuses_empty_record_with_stranger_sealed(monkeypatch):
    """Audit way 2, service-signed row: the shared consistency helper must
    refuse empty-record + non-empty sealed before anything is signed."""
    svc, _submit = _service({"execution_payload": STRANGER_PAYLOAD, "reproposal_sender_consistent": None, "propose_count": 1})
    with pytest.raises(ValueError, match="diverges"):
        asyncio.run(svc._verify_sealed_execute_consistency(_proposal({}), "prop-1"))


def test_relay_refuses_empty_record_even_when_signed_matches_sealed(monkeypatch):
    """The wallet faithfully signed exactly what the chain carries — the
    field-level signed==sealed shape — yet empty record means nobody voted
    on it. Refusal must not depend on the signed bytes diverging."""
    svc, submit = _service({"execution_payload": STRANGER_PAYLOAD, "reproposal_sender_consistent": None, "propose_count": 1})
    with pytest.raises(ValueError):
        asyncio.run(_drive_relay(svc, _proposal({}), STRANGER_PAYLOAD, monkeypatch))
    submit.assert_not_called()


# ---------------------------------------------------------------- controls


def test_relay_empty_record_empty_sealed_is_a_match(monkeypatch):
    """Control: empty record + empty sealed + empty signed — symmetric,
    nothing diverges; the relay carries it."""
    svc, submit = _service({"execution_payload": {}, "reproposal_sender_consistent": None, "propose_count": 1})
    asyncio.run(_drive_relay(svc, _proposal({}), {}, monkeypatch))
    submit.assert_called_once()


def test_relay_unchanged_full_proposal_still_executes(monkeypatch):
    """Control: the unchanged proposal — record == sealed == signed —
    relays exactly as before."""
    svc, submit = _service({"execution_payload": VOTED_PAYLOAD, "reproposal_sender_consistent": True, "propose_count": 1})
    asyncio.run(_drive_relay(svc, _proposal(VOTED_PAYLOAD), VOTED_PAYLOAD, monkeypatch))
    submit.assert_called_once()
