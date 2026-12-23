"""#5155 CLI signing pins: ``governance execute`` never wallet-signs a payload
that diverges from the one voters approved (AUDIT-GOV-EXECUTE-UNVOTED-PAYLOAD-1).

#5118 gave the CLI the lineage check, but lineage is blind exactly in the two
cases the audit nails: only the stranger's PROPOSE sealed (one propose — the
lineage field reads null) and the proposer amending after the vote (same
sender — consistent). The service record is what voters saw; the CLI now
compares the sealed payload against it before signing, shows the payload to
the signer, and refuses on divergence either way.
"""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest
from click.testing import CliRunner

pytest.importorskip("aitbc.crypto.signature_recovery", reason="signing path needs the crypto package")

from eth_keys import keys  # noqa: E402

from aitbc_cli.commands.governance import governance  # noqa: E402

VOTED_PAYLOAD = {"action": "parameter_change", "parameter": "some_param", "value": "voted"}
SUBSTITUTED_PAYLOAD = {"action": "parameter_change", "parameter": "governance_executors", "value": "0xstranger"}
AMENDED_PAYLOAD = {"action": "parameter_change", "parameter": "some_param", "value": "amended-after-vote"}

PK = keys.PrivateKey(b"\x0d" * 32)
ADDR = PK.public_key.to_checksum_address()


def _fake_rpc_client(sealed: dict):
    client = MagicMock()
    client.get = lambda *a, **k: sealed
    return client


def _fake_service_client(captured: dict, record: object):
    """The governance-service API client. ``get`` routes the proposal-record
    fetch; everything else answers the benign config shape the command reads."""
    client = MagicMock()

    def _get(path, *a, **k):
        if isinstance(path, str) and path.startswith("/v1/governance/proposals/"):
            return record
        return {"voting_period_blocks": 7200, "emergency_voting_period_blocks": 3600}

    def _post(path, json=None, **kw):
        captured["path"], captured["json"] = path, json
        return {"ok": True}

    client.get = _get
    client.post = _post
    return client


def _execute(sealed: dict, record: object):
    captured: dict = {}
    sign_calls: list[dict] = []

    def _capture_sign(http_client, chain_id, private_key, signer_address, tx_type, payload):
        sign_calls.append({"tx_type": tx_type, "payload": payload})
        return {"signed": True}

    with (
        patch("aitbc_cli.commands.governance._get_client", return_value=_fake_service_client(captured, record)),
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


# ---------------------------------------------------------------- defect pins


def test_refuses_when_only_strangers_propose_sealed():
    """Audit case 1: one PROPOSE — the stranger's — so the lineage field is
    null and the #5118 check is blind. The sealed payload diverges from the
    voted record: refuse, sign nothing."""
    result, sign_calls = _execute(
        {"execution_payload": SUBSTITUTED_PAYLOAD, "reproposal_sender_consistent": None, "propose_count": 1},
        {"proposal_id": "prop_9", "execution_payload": VOTED_PAYLOAD},
    )
    assert result.exit_code != 0
    assert "diverges" in result.output or "voters" in result.output
    assert sign_calls == [], "nothing may be signed once the substitution is visible"


def test_refuses_post_vote_amendment_same_sender():
    """Audit case 2: same-sender amendment — lineage consistent, but the
    sealed payload is no longer what voters approved. Refuse, sign nothing."""
    result, sign_calls = _execute(
        {"execution_payload": AMENDED_PAYLOAD, "reproposal_sender_consistent": True, "propose_count": 2},
        {"proposal_id": "prop_9", "execution_payload": VOTED_PAYLOAD},
    )
    assert result.exit_code != 0
    assert "diverges" in result.output or "voters" in result.output
    assert sign_calls == []


def test_refuses_when_service_has_no_record():
    """The no-record answer: nothing exists to compare against — the record
    fetch itself fails and nothing is signed. A recordless manual proposal
    cannot execute through the service either, so this is the honest early
    answer, not a new restriction."""
    result, sign_calls = _execute(
        {"execution_payload": VOTED_PAYLOAD, "propose_count": 1},
        None,
    )
    assert result.exit_code != 0
    assert sign_calls == []


# ---------------------------------------------------------------- control pins


def test_signs_unchanged_proposal_and_shows_payload():
    """Control: sealed == record signs exactly as before — and the signer is
    shown the payload being signed (the audit's display requirement)."""
    result, sign_calls = _execute(
        {"execution_payload": VOTED_PAYLOAD, "reproposal_sender_consistent": None, "propose_count": 1},
        {"proposal_id": "prop_9", "execution_payload": VOTED_PAYLOAD},
    )
    assert result.exit_code == 0, result.output
    assert len(sign_calls) == 1
    assert sign_calls[0]["payload"]["execution_payload"] == VOTED_PAYLOAD
    assert "voted" in result.output, "the payload content must be visible to the signer"


def test_empty_record_payload_refuses_on_nonempty_sealed():
    """#5194 inverts the fail-open this pin documented at #5155 (the audit:
    "The CLI test calls this an 'empty-record-payload fail-open control', so
    it was a choice" — overruled): an empty record carries no reference,
    which means nothing was voted on — a non-empty sealed payload diverges
    by definition. Refuse, sign nothing."""
    result, sign_calls = _execute(
        {"execution_payload": VOTED_PAYLOAD, "propose_count": 1},
        {"proposal_id": "prop_9", "execution_payload": {}},
    )
    assert result.exit_code != 0, result.output
    assert sign_calls == []


def test_empty_record_empty_sealed_signs():
    """Control: empty record + empty sealed — symmetric, nothing diverges;
    the only empty case that still signs."""
    result, sign_calls = _execute(
        {"execution_payload": {}, "propose_count": 1},
        {"proposal_id": "prop_9", "execution_payload": {}},
    )
    assert result.exit_code == 0, result.output
    assert len(sign_calls) == 1


def test_divergent_lineage_still_refuses():
    """Composition: the #5118 lineage refusal is unchanged — divergent
    lineage refuses before signing even when the payloads happen to match."""
    result, sign_calls = _execute(
        {
            "execution_payload": VOTED_PAYLOAD,
            "reproposal_sender_consistent": False,
            "original_sender": "0xoriginal",
            "sender": "0xstranger",
            "propose_count": 2,
        },
        {"proposal_id": "prop_9", "execution_payload": VOTED_PAYLOAD},
    )
    assert result.exit_code != 0
    assert "different sender" in result.output
    assert sign_calls == []
