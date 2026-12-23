"""#5120 cross-package contract pin: the execution_payload shapes the governance
service/CLI seal must be shapes the block builder accepts.

This is the audit's completion dead-end made into a permanent contract test:
before the fix, a default-fields parameter_change proposal sealed ``{}`` or the
``--params`` shape (``new_value`` rather than the chain-contract ``value`` key),
and ``_validate_governance_payload`` rejected both at every EXECUTE — such
proposals could never complete. The repair lives in
``aitbc.governance.onchain.resolve_execution_payload``; this test guards the
contract end-to-end so a future tightening of the builder contract cannot
silently re-break the governance producers.
"""

from aitbc.governance.onchain import resolve_execution_payload
from aitbc_chain.consensus.poa import _validate_governance_payload

EXECUTE_BASE = {"proposal_id": "prop_x", "executor": "0x" + "22" * 20}


def builder_errors(execution_payload: dict) -> list[str]:
    return _validate_governance_payload("GOVERNANCE_EXECUTE", {**EXECUTE_BASE, "execution_payload": execution_payload})


class TestBuilderRejectsTheAuditShapes:
    """Controls: the audit's rejected shapes really are rejected — the test
    exercises the real validator, not a strawman."""

    def test_empty_payload_rejected(self):
        assert any("value" in e for e in builder_errors({}))

    def test_params_shape_without_value_key_rejected(self):
        shape = {"target_service": "market", "parameter_name": "min_order_amount", "old_value": "10", "new_value": "20"}
        assert "value" not in shape  # the raw params shape, before resolution
        assert any("value" in e for e in builder_errors(shape))


class TestResolvedShapesAreAccepted:
    def test_cli_params_shape_resolves_to_builder_valid(self):
        """The CLI default: --params JSON doubles as the execution payload."""
        resolved = resolve_execution_payload(
            "parameter_change",
            {"target_service": "market", "parameter_name": "min_order_amount", "old_value": "10", "new_value": "20"},
        )
        assert builder_errors(resolved) == []

    def test_service_api_shape_resolves_to_builder_valid(self):
        """The service API default: empty execution_payload, the change described
        in proposal_value — the fallback source."""
        resolved = resolve_execution_payload(
            "parameter_change", {}, {"target_service": "poolhub", "parameter_name": "fee", "new_value": "7"}
        )
        assert builder_errors(resolved) == []

    def test_explicit_chain_contract_shape_accepted(self):
        resolved = resolve_execution_payload("parameter_change", {"parameter": "governance_executors", "value": "0xabc"})
        assert builder_errors(resolved) == []

    def test_record_only_action_accepted(self):
        resolved = resolve_execution_payload("general", {"note": "record only"})
        assert builder_errors(resolved) == []
