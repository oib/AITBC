"""#5118 signing-layer pins: the service never signs a stranger-substituted
or post-voting-amended payload (AUDIT-BN-REPROPOSE-REPLACES-PAYLOAD-1).

The v42 consensus gate is the real refusal; this layer is defence in depth
for chains whose history predates the rung and for the window before
activation. Two independent facts, both refusals:

1. ``reproposal_sender_consistent`` False — the sealed propose chain carries
   a foreign sender, so the newest payload is not the original proposer's.
2. sealed payload diverges from the recorded (voted-on) payload — either an
   attack or a post-voting amendment; both need human review.

Absent lineage fields (pre-#5118 node) fail open — the check must not become
a new prerequisite for executing against older nodes.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from governance_service.services.governance_service_execution import _ExecutionMixin

VOTED_PAYLOAD = {"action": "parameter_change", "parameter": "some_param", "value": "voted"}
SUBSTITUTED_PAYLOAD = {"action": "parameter_change", "parameter": "governance_executors", "value": "0xstranger"}


def _service(sealed: dict | None) -> tuple[_ExecutionMixin, AsyncMock]:
    svc = _ExecutionMixin()
    blockchain = SimpleNamespace()
    blockchain.get_sealed_governance_proposal = AsyncMock(return_value=sealed)
    blockchain.submit_governance_tx = AsyncMock(return_value={"tx_hash": "0xabc", "block_height": 99})
    svc._blockchain = blockchain
    return svc, blockchain.submit_governance_tx


def _proposal(payload: dict | None = None) -> SimpleNamespace:
    return SimpleNamespace(
        proposal_id="prop-1",
        chain_id="ait-test",
        execution_payload=VOTED_PAYLOAD if payload is None else payload,
    )


def _run(coro):
    return asyncio.run(coro)


# ---------------------------------------------------------------- defect pins


def test_refuses_stranger_substituted_lineage():
    """Defect: a divergent sender lineage refuses — pre-fix the service signs
    whatever the newest-sealed propose carries, attack included."""
    svc, submit = _service(
        {
            "execution_payload": SUBSTITUTED_PAYLOAD,
            "reproposal_sender_consistent": False,
            "original_sender": "0xoriginal",
            "sender": "0xstranger",
            "propose_count": 2,
        }
    )
    with pytest.raises(ValueError, match="different sender"):
        _run(svc._submit_service_signed_execute(_proposal(), "prop-1", "0xexecutor"))
    submit.assert_not_called()


def test_refuses_payload_diverging_from_voted():
    """Defect: sealed payload diverging from the voted record refuses — a
    post-voting amendment never executes silently even when senders match."""
    svc, submit = _service(
        {
            "execution_payload": SUBSTITUTED_PAYLOAD,
            "reproposal_sender_consistent": True,
            "propose_count": 2,
        }
    )
    with pytest.raises(ValueError, match="diverges"):
        _run(svc._submit_service_signed_execute(_proposal(), "prop-1", "0xexecutor"))
    submit.assert_not_called()


# ---------------------------------------------------------------- control pins


def test_signs_when_lineage_and_payload_consistent():
    """Control: the happy path is untouched — consistent lineage plus the
    voted payload signs and submits exactly as before."""
    svc, submit = _service(
        {
            "execution_payload": VOTED_PAYLOAD,
            "reproposal_sender_consistent": None,
            "propose_count": 1,
        }
    )
    tx_hash, height = _run(svc._submit_service_signed_execute(_proposal(), "prop-1", "0xexecutor"))
    assert tx_hash == "0xabc"
    assert submit.called
    signed_payload = submit.call_args.kwargs["payload"]
    assert signed_payload["execution_payload"] == VOTED_PAYLOAD


def test_absent_lineage_fields_fail_open():
    """Control: a pre-#5118 node carries no lineage fields — execution must
    not gain a new prerequisite against older nodes (the v42 consensus gate
    is the real refusal; this layer is additive)."""
    svc, submit = _service({"execution_payload": VOTED_PAYLOAD})
    tx_hash, _ = _run(svc._submit_service_signed_execute(_proposal(), "prop-1", "0xexecutor"))
    assert tx_hash == "0xabc"
    assert submit.called


def test_empty_record_payload_refuses_on_nonempty_sealed():
    """#5194 inverts the skip this pin documented (the auditor overruled the
    empty-record fail-open explicitly): an empty record carries no reference,
    which means nothing was voted on — a non-empty sealed payload diverges by
    definition. Refuse rather than sign."""
    svc, submit = _service({"execution_payload": {"action": "parameter_change", "parameter": "p", "value": "x"}})
    with pytest.raises(ValueError, match="diverges"):
        _run(svc._submit_service_signed_execute(_proposal(payload={}), "prop-1", "0xexecutor"))
    assert not submit.called


def test_empty_record_empty_sealed_signs():
    """Control: empty record + empty sealed — symmetric, nothing diverges;
    the only empty case that still signs."""
    svc, submit = _service({"execution_payload": {}})
    tx_hash, _ = _run(svc._submit_service_signed_execute(_proposal(payload={}), "prop-1", "0xexecutor"))
    assert tx_hash == "0xabc"
    assert submit.called
