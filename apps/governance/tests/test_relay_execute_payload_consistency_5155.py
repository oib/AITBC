"""#5155 relay pins: a wallet-signed EXECUTE whose payload diverges from the
payload voters approved is refused, never relayed (AUDIT-GOV-EXECUTE-UNVOTED-PAYLOAD-1).

``_relay_execute_tx`` field-checked the signed tx's proposal id, executor and
chain id — but not the payload bytes, so a CLI or hand-rolled wallet could
have the service relay an EXECUTE carrying a stranger-substituted or
post-voting-amended payload. The service-signed path has compared since
#5118; these pins hold the client-signed relay to the same consistency
facts plus the client-specific one: the signed bytes must equal the record.

``_verify_client_signed_tx`` is patched out here — signature structure and
the actor binding are orthogonal surfaces with their own pins (#3253, #5119);
what this suite isolates is the payload-consistency decision.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from governance_service.services.governance_service_execution import _ExecutionMixin

VOTED_PAYLOAD = {"action": "parameter_change", "parameter": "some_param", "value": "voted"}
SUBSTITUTED_PAYLOAD = {"action": "parameter_change", "parameter": "governance_executors", "value": "0xstranger"}
AMENDED_PAYLOAD = {"action": "parameter_change", "parameter": "some_param", "value": "amended-after-vote"}


def _service(sealed: dict | None) -> tuple[_ExecutionMixin, AsyncMock]:
    svc = _ExecutionMixin()
    blockchain = SimpleNamespace()
    blockchain.get_sealed_governance_proposal = AsyncMock(return_value=sealed)
    blockchain.submit_signed_governance_tx = AsyncMock(return_value={"tx_hash": "0xabc", "block_height": 99})
    svc._blockchain = blockchain
    # signature structure / actor binding is orthogonal — own pins elsewhere
    svc._verify_client_signed_tx = lambda *a, **k: None
    return svc, blockchain.submit_signed_governance_tx


def _proposal(payload: dict | None = None) -> SimpleNamespace:
    return SimpleNamespace(
        proposal_id="prop-1",
        chain_id="ait-test",
        execution_payload=VOTED_PAYLOAD if payload is None else payload,
    )


def _signed_tx(payload: dict) -> dict:
    return {
        "type": "GOVERNANCE_EXECUTE",
        "payload": {"proposal_id": "prop-1", "executor": "0xexecutor", "chain_id": "ait-test", "execution_payload": payload},
    }


def _run(coro):
    return asyncio.run(coro)


def _drive(svc, proposal, signed_payload, monkeypatch):
    monkeypatch.setattr("governance_service.services.governance_service_execution.settings.enable_onchain_submission", True)
    monkeypatch.setattr("governance_service.services.governance_service_execution.settings.proposer_private_key", "")
    return svc._relay_execute_tx(proposal, "prop-1", "0xexecutor", _signed_tx(signed_payload))


# ---------------------------------------------------------------- defect pins


def test_refuses_stranger_only_propose_sealed(monkeypatch):
    """Audit case 1: only the stranger's PROPOSE sealed. Lineage is null (one
    propose) — the field the old code keyed on is blind here; the sealed
    payload diverges from the voted record and the relay must refuse."""
    svc, submit = _service(
        {
            "execution_payload": SUBSTITUTED_PAYLOAD,
            "reproposal_sender_consistent": None,
            "propose_count": 1,
        }
    )
    with pytest.raises(ValueError, match="diverges"):
        _run(_drive(svc, _proposal(), SUBSTITUTED_PAYLOAD, monkeypatch))
    submit.assert_not_called()


def test_refuses_post_vote_amendment_same_sender(monkeypatch):
    """Audit case 2: the proposer amends after the vote — same sender, so
    lineage reads consistent, yet the sealed payload is no longer what
    voters approved. The relay must refuse on the record comparison."""
    svc, submit = _service(
        {
            "execution_payload": AMENDED_PAYLOAD,
            "reproposal_sender_consistent": True,
            "propose_count": 2,
        }
    )
    with pytest.raises(ValueError, match="diverges"):
        _run(_drive(svc, _proposal(), AMENDED_PAYLOAD, monkeypatch))
    submit.assert_not_called()


def test_refuses_signed_bytes_diverging_from_record(monkeypatch):
    """The client-specific case: sealed == record (honest chain state) but
    the wallet signed something else — v13 would reject it at apply, and an
    honest relay refuses rather than relaying a doomed or divergent tx."""
    svc, submit = _service(
        {
            "execution_payload": VOTED_PAYLOAD,
            "reproposal_sender_consistent": None,
            "propose_count": 1,
        }
    )
    with pytest.raises(ValueError, match="does not match|diverges"):
        _run(_drive(svc, _proposal(), SUBSTITUTED_PAYLOAD, monkeypatch))
    submit.assert_not_called()


# ---------------------------------------------------------------- control pins


def test_relays_unchanged_proposal(monkeypatch):
    """Control: an unchanged proposal still executes — signed == sealed ==
    record, lineage fine, the relay submits exactly as before."""
    svc, submit = _service(
        {
            "execution_payload": VOTED_PAYLOAD,
            "reproposal_sender_consistent": None,
            "propose_count": 1,
        }
    )
    tx_hash, height = _run(_drive(svc, _proposal(), VOTED_PAYLOAD, monkeypatch))
    assert tx_hash == "0xabc"
    submit.assert_called_once()


def test_refuses_honest_signer_when_sealed_diverges(monkeypatch):
    """The consistency check's unique case: the wallet signed exactly what
    voters approved, but the sealed chain payload is the stranger's — the tx
    is doomed at apply (v13 binds signed == sealed) and the relay refuses
    honestly instead of relaying it. This pin binds the sealed-vs-record
    verification; the audit-case pins are doubly covered because they sign
    the substituted payload itself."""
    svc, submit = _service(
        {
            "execution_payload": SUBSTITUTED_PAYLOAD,
            "reproposal_sender_consistent": None,
            "propose_count": 1,
        }
    )
    with pytest.raises(ValueError, match="diverges"):
        _run(_drive(svc, _proposal(), VOTED_PAYLOAD, monkeypatch))
    submit.assert_not_called()


def test_empty_record_payload_refuses_on_nonempty_sealed(monkeypatch):
    """#5194 inverts the fail-open this pin documented at #5155 (the auditor
    overruled it explicitly): an empty record carries no reference, which
    means nothing was voted on — a non-empty sealed payload diverges by
    definition. Refuse rather than relay."""
    svc, submit = _service(
        {
            "execution_payload": {"action": "parameter_change", "parameter": "p", "value": "x"},
            "reproposal_sender_consistent": None,
            "propose_count": 1,
        }
    )
    with pytest.raises(ValueError):
        _run(_drive(svc, _proposal(payload={}), {"action": "parameter_change", "parameter": "p", "value": "x"}, monkeypatch))
    submit.assert_not_called()


def test_empty_record_empty_sealed_relays(monkeypatch):
    """Control: empty record + empty sealed — symmetric, nothing diverges;
    the only empty case that still relays."""
    svc, submit = _service(
        {
            "execution_payload": {},
            "reproposal_sender_consistent": None,
            "propose_count": 1,
        }
    )
    tx_hash, _ = _run(_drive(svc, _proposal(payload={}), {}, monkeypatch))
    assert tx_hash == "0xabc"
    submit.assert_called_once()


def test_divergent_lineage_still_refuses(monkeypatch):
    """Composition: the #5118 lineage refusal must hold in the relay path —
    a divergent lineage refuses even when payloads happen to match."""
    svc, submit = _service(
        {
            "execution_payload": VOTED_PAYLOAD,
            "reproposal_sender_consistent": False,
            "original_sender": "0xoriginal",
            "sender": "0xstranger",
            "propose_count": 2,
        }
    )
    with pytest.raises(ValueError, match="different sender"):
        _run(_drive(svc, _proposal(), VOTED_PAYLOAD, monkeypatch))
    submit.assert_not_called()
