"""#5194 CLI pins: ``governance execute-cross-chain`` never signs a payload
nobody voted on, and an empty record is not a match on any execute path
(AUDIT-GOV-CROSSCHAIN-UNVOTED-PAYLOAD-1).

Way 1: the cross-chain builder compared nothing with the record — it read
whatever each chain held for the id and signed it, so when only a
stranger's PROPOSE is sealed the honest proposer signs the stranger's
payload. Way 2: the record comparison in ``execute`` keys on a non-empty
record — empty record + non-empty sealed signed freely.

The command must also show the payload before signing, and an unchanged
proposal must still execute.
"""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest
from click.testing import CliRunner

pytest.importorskip("aitbc.crypto.signature_recovery", reason="signing path needs the crypto package")

from eth_keys import keys  # noqa: E402

from aitbc_cli.commands.governance import governance  # noqa: E402

VOTED_PAYLOAD = {"action": "parameter_change", "parameter": "some_param", "value": "voted"}
STRANGER_PAYLOAD = {"action": "parameter_change", "parameter": "governance_executors", "value": "0xstranger"}

PK = keys.PrivateKey(b"\x0d" * 32)
ADDR = PK.public_key.to_checksum_address()


def _fake_rpc_client(sealed: dict):
    client = MagicMock()
    client.get = lambda *a, **k: sealed
    return client


def _fake_service_client(captured: dict, record: object):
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


def _record(payload: dict | None, targets: list[str] | None = None) -> dict:
    return {
        "proposal_id": "prop_9",
        "proposer_id": ADDR,
        "chain_id": "c",
        "execution_payload": payload,
        "proposal_value": {"target_chains": targets or ["c"]},
    }


def _cross_chain(sealed: dict, record: object):
    captured: dict = {}
    sign_calls: list[dict] = []

    def _capture_sign(http_client, chain_id, private_key, signer_address, tx_type, payload):
        sign_calls.append({"tx_type": tx_type, "payload": payload, "chain_id": chain_id})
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
        result = CliRunner().invoke(governance, ["execute-cross-chain", "--proposal-id", "prop_9"])
    return result, sign_calls, captured


# ---------------------------------------------------------------- defect pins


def test_crosschain_refuses_when_only_strangers_propose_sealed():
    """Audit way 1 row 2: only the stranger's PROPOSE sealed on the target
    chain. The builder must compare against the record and refuse — sign
    nothing."""
    result, sign_calls, captured = _cross_chain(
        {"execution_payload": STRANGER_PAYLOAD, "reproposal_sender_consistent": None, "propose_count": 1},
        _record(VOTED_PAYLOAD),
    )
    assert result.exit_code != 0, result.output
    assert "diverges" in result.output or "voters" in result.output
    assert sign_calls == [], "nothing may be signed once the substitution is visible"
    assert "json" not in captured or not (captured.get("json") or {}).get("signed_txs"), "no signed txs may reach the service"


def test_crosschain_refuses_post_vote_amendment():
    """Audit way 1 row 3: the proposer amended after the vote — same code,
    the sealed payload is not what voters approved. Refuse, sign nothing."""
    amended = {"action": "parameter_change", "parameter": "some_param", "value": "amended-after-vote"}
    result, sign_calls, _captured = _cross_chain(
        {"execution_payload": amended, "reproposal_sender_consistent": True, "propose_count": 2},
        _record(VOTED_PAYLOAD),
    )
    assert result.exit_code != 0, result.output
    assert sign_calls == []


def test_crosschain_refuses_empty_record_with_nonempty_sealed():
    """Audit way 2: record empty, sealed non-empty — empty is not a match.
    Refuse, sign nothing."""
    result, sign_calls, _captured = _cross_chain(
        {"execution_payload": STRANGER_PAYLOAD, "reproposal_sender_consistent": None, "propose_count": 1},
        _record({}),
    )
    assert result.exit_code != 0, result.output
    assert sign_calls == []


def test_execute_refuses_empty_record_with_nonempty_sealed():
    """Audit way 2 on the plain execute path: the non-empty guard in the
    #5155 check made empty records skip the comparison. Now refusal."""
    captured: dict = {}
    sign_calls: list[dict] = []

    def _capture_sign(http_client, chain_id, private_key, signer_address, tx_type, payload):
        sign_calls.append({"tx_type": tx_type, "payload": payload})
        return {"signed": True}

    with (
        patch(
            "aitbc_cli.commands.governance._get_client",
            return_value=_fake_service_client(captured, {"proposal_id": "prop_9", "execution_payload": {}}),
        ),
        patch("aitbc_cli.commands.governance._wallet_signer", return_value=(ADDR, PK.to_hex())),
        patch(
            "aitbc_cli.commands.governance._governance_rpc",
            return_value=(
                _fake_rpc_client(
                    {"execution_payload": STRANGER_PAYLOAD, "reproposal_sender_consistent": None, "propose_count": 1}
                ),
                "c",
            ),
        ),
        patch("aitbc_cli.commands.governance._sign_governance_tx", side_effect=_capture_sign),
        patch("aitbc_cli.commands.governance.output"),
    ):
        result = CliRunner().invoke(governance, ["execute", "--proposal-id", "prop_9"])
    assert result.exit_code != 0, result.output
    assert sign_calls == []


# ---------------------------------------------------------------- controls


def test_crosschain_shows_payload_before_signing():
    """The audit's display requirement: the signer sees the exact payload
    being signed, per chain — nobody signs blind."""
    result, sign_calls, _captured = _cross_chain(
        {"execution_payload": VOTED_PAYLOAD, "reproposal_sender_consistent": None, "propose_count": 1},
        _record(VOTED_PAYLOAD),
    )
    assert result.exit_code == 0, result.output
    assert "voted" in result.output, "the payload content must be visible to the signer before signing"


def test_crosschain_signs_unchanged_proposal():
    """Control: sealed == record signs exactly as before — the unchanged
    proposal still executes on the cross-chain path."""
    result, sign_calls, _captured = _cross_chain(
        {"execution_payload": VOTED_PAYLOAD, "reproposal_sender_consistent": None, "propose_count": 1},
        _record(VOTED_PAYLOAD),
    )
    assert result.exit_code == 0, result.output
    assert len(sign_calls) == 1
    assert sign_calls[0]["payload"]["execution_payload"] == VOTED_PAYLOAD


def test_crosschain_empty_record_empty_sealed_is_a_match():
    """Control: empty record + empty sealed — symmetric, nothing diverges."""
    result, sign_calls, _captured = _cross_chain(
        {"execution_payload": {}, "reproposal_sender_consistent": None, "propose_count": 1},
        _record({}),
    )
    assert result.exit_code == 0, result.output
    assert len(sign_calls) == 1
