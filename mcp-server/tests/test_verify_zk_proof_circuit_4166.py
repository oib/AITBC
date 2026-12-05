"""#4166 (AUDIT-MCPS-VERIFY-ZK-PROOF-OMITTED-CIRCUIT-NOT-PROOF-METADATA-1):

``verify_zk_proof`` claimed an omitted ``circuit_name`` "uses proof
metadata". The coordinator reads no metadata: since #4173 an omitted name
resolves to the receipt circuit *before* the route's receipt-circuit guard
and is refused with 400 — so the old text described a call that cannot
succeed, and naming either receipt circuit is refused the same way.

The tool now requires ``circuit_name``, states what the coordinator
actually does, and refuses the receipt circuit names client-side with a
pointer to ``verify_zk_job_receipt``.
"""

from __future__ import annotations

import inspect
import json
import sys
from pathlib import Path
from unittest import mock

MCP_SERVER_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(MCP_SERVER_DIR))

import aitbc_mcp_zk_tools as zk_tools  # noqa: E402


def test_circuit_name_is_required():
    param = inspect.signature(zk_tools.verify_zk_proof).parameters["circuit_name"]
    assert param.default is inspect.Parameter.empty


def test_circuit_name_field_text_is_honest():
    """No 'proof metadata' claim — the coordinator picks the key by name."""
    import typing

    hints = typing.get_type_hints(zk_tools.verify_zk_proof, include_extras=True)
    ann = hints["circuit_name"]
    descriptions = [getattr(m, "description", "") for m in getattr(ann, "__metadata__", ())]
    text = " ".join(descriptions)
    assert "metadata" not in text
    assert "verify_zk_job_receipt" in text


def _drive(circuit_name):
    http_spy = mock.Mock(return_value={"verified": True})
    with mock.patch.object(zk_tools, "_run_http", http_spy):
        out = zk_tools.verify_zk_proof(
            proof={"pi_a": "a"},
            public_signals=["1"],
            circuit_name=circuit_name,
            host="test-host",
        )
    return json.loads(out), http_spy


def test_receipt_circuits_refused_with_pointer():
    for name in ("receipt_model", "receipt_public"):
        out, http_spy = _drive(name)
        assert "verify_zk_job_receipt" in out["error"]
        http_spy.assert_not_called()


def test_non_receipt_circuit_is_sent():
    out, http_spy = _drive("ml_inference")
    assert out == {"verified": True}
    http_spy.assert_called_once()
    body = http_spy.call_args.args[5]
    assert body["circuit_name"] == "ml_inference"
    assert body["proof"] == {"pi_a": "a"}
    assert body["public_signals"] == ["1"]
