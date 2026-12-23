"""#5118 CLI signing pins: ``governance execute`` never wallet-signs a
stranger-substituted payload (AUDIT-BN-REPROPOSE-REPLACES-PAYLOAD-1).

The CLI has no independent record of what voters approved — its one
verifiable fact is the sender lineage the node now exposes: when the
newest-sealed propose is not the original sender's, the payload it carries
is the stranger's and signing it executes the substitution. Absent lineage
fields (pre-#5118 node) fail open — the v42 consensus gate is the real
refusal.
"""

from __future__ import annotations

from unittest.mock import patch

import pytest
from click.testing import CliRunner

pytest.importorskip("aitbc.crypto.signature_recovery", reason="signing path needs the crypto package")

from eth_keys import keys  # noqa: E402

from aitbc_cli.commands.governance import governance  # noqa: E402
from unittest.mock import MagicMock  # noqa: E402


def _fake_rpc_client(sealed: dict):
    client = MagicMock()
    client.get = lambda *a, **k: sealed
    return client


def _fake_client(captured: dict, status: dict | None = None):
    client = MagicMock()

    def _post(path, json=None, **kw):
        captured["path"], captured["json"] = path, json
        return {"ok": True}

    client.post = _post

    def _get(path, *a, **k):
        # #5194: execute compares the sealed payload against the proposal
        # record on every path — the record fetch answers the consistent
        # world (record == what the harness seals).
        if isinstance(path, str) and path.startswith("/v1/governance/proposals/"):
            return {"proposal_id": path.rsplit("/", 1)[-1], "execution_payload": SEALED_PAYLOAD}
        return (
            status
            if status is not None
            else {
                "voting_period_blocks": 7200,
                "emergency_voting_period_blocks": 3600,
            }
        )

    client.get = _get
    return client


PK = keys.PrivateKey(b"\x0d" * 32)
ADDR = PK.public_key.to_checksum_address()

SEALED_PAYLOAD = {"action": "parameter_change", "parameter": "p", "value": "voted"}


def _execute_with_sealed(sealed: dict):
    captured: dict = {}
    sign_calls: list[dict] = []

    def _capture_sign(http_client, chain_id, private_key, signer_address, tx_type, payload):
        sign_calls.append({"tx_type": tx_type, "payload": payload})
        return {"signed": True}

    with (
        patch("aitbc_cli.commands.governance._get_client", return_value=_fake_client(captured)),
        patch("aitbc_cli.commands.governance._wallet_signer", return_value=(ADDR, PK.to_hex())),
        patch(
            "aitbc_cli.commands.governance._governance_rpc",
            return_value=(_fake_rpc_client(sealed), "c"),
        ),
        patch("aitbc_cli.commands.governance._sign_governance_tx", side_effect=_capture_sign),
        patch("aitbc_cli.commands.governance.output"),
    ):
        result = CliRunner().invoke(governance, ["execute", "--proposal-id", "prop_9"])
    return result, sign_calls


def test_execute_refuses_stranger_substituted_lineage():
    """Defect: divergent sender lineage — the CLI refuses before signing;
    pre-fix it signs the stranger's payload verbatim."""
    result, sign_calls = _execute_with_sealed(
        {
            "execution_payload": SEALED_PAYLOAD,
            "reproposal_sender_consistent": False,
            "original_sender": "0xoriginal",
            "sender": "0xstranger",
            "propose_count": 2,
        }
    )
    assert result.exit_code != 0
    assert "different sender" in result.output
    assert sign_calls == [], "nothing may be signed once the substitution is visible"


def test_execute_signs_when_lineage_consistent():
    """Control: consistent lineage signs exactly as before."""
    result, sign_calls = _execute_with_sealed(
        {
            "execution_payload": SEALED_PAYLOAD,
            "reproposal_sender_consistent": True,
            "propose_count": 2,
        }
    )
    assert result.exit_code == 0, result.output
    assert len(sign_calls) == 1
    assert sign_calls[0]["payload"]["execution_payload"] == SEALED_PAYLOAD


def test_execute_signs_when_lineage_fields_absent():
    """Control: a pre-#5118 node exposes no lineage fields — the CLI must not
    gain a new hard prerequisite against older nodes."""
    result, sign_calls = _execute_with_sealed({"execution_payload": SEALED_PAYLOAD})
    assert result.exit_code == 0, result.output
    assert len(sign_calls) == 1
