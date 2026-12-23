"""Pins for #1131: CLI governance writes carry the route signature.

The governance service (#1091) refuses unsigned write bodies. The CLI must
sign: votes sign the whole body from the voter's key, execute/close sign
{"action": ..., "proposal_id": ...} from caller_address, and proposals sign
the unsigned body. Tests capture the posted JSON and verify the signature
the way the service does.
"""

from __future__ import annotations

import contextlib
import json
from unittest.mock import MagicMock, patch

import pytest
from click.testing import CliRunner
from eth_keys import keys
from eth_utils import keccak

pytest.importorskip("aitbc.crypto.signature_recovery", reason="signature checks need the crypto package")

from aitbc.crypto.signature_recovery import verify_signature  # noqa: E402

from aitbc_cli.commands.governance import _sign_body, governance  # noqa: E402
from aitbc_cli.utils.http_client import NetworkError  # noqa: E402

PK = keys.PrivateKey(b"\x0d" * 32)
ADDR = PK.public_key.to_checksum_address()

# governance_service is importable for the service-side reconstruction check
_GOV_SRC = str(__import__("pathlib").Path(__file__).resolve().parents[2] / "apps" / "governance" / "src")
if _GOV_SRC not in __import__("sys").path:
    __import__("sys").path.insert(0, _GOV_SRC)


def _verify(addr: str, sig: str, payload: dict) -> bool:
    msg = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
    try:
        return verify_signature(keccak(msg), sig, addr)
    except (ValueError, TypeError):
        return False


def _fake_client(captured: dict, status: dict | None = None):
    client = MagicMock()

    def _post(path, json=None, **kw):
        captured["path"], captured["json"] = path, json
        return {"ok": True}

    client.post = _post

    def _get(path, *a, **k):
        # #5194: execute now compares the sealed payload against the proposal
        # record on every path — the record fetch must answer a record carrying
        # exactly what the harness seals (the consistent real world), not the
        # params-shaped default.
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


def test_sign_body_roundtrips_service_verification() -> None:
    payload = {"b": 2, "a": "x"}
    sig = _sign_body(PK.to_hex(), payload)
    assert _verify(ADDR, sig, payload)


def test_close_posts_signed_body() -> None:
    captured: dict = {}
    with (
        patch("aitbc_cli.commands.governance._get_client", return_value=_fake_client(captured)),
        patch("aitbc_cli.commands.governance._wallet_signer", return_value=(ADDR, PK.to_hex())),
        patch("aitbc_cli.commands.governance.output"),
    ):
        result = CliRunner().invoke(governance, ["close", "--proposal-id", "prop_1"])
    assert result.exit_code == 0, result.output
    body = captured["json"]
    assert body["caller_address"] == ADDR
    assert _verify(
        ADDR,
        str(body["signature"]),
        {"action": "close", "proposal_id": "prop_1", "timestamp": body["timestamp"]},
    )


def _fake_rpc_client(sealed: dict):
    client = MagicMock()
    client.get = lambda *a, **k: sealed
    return client


SEALED_PAYLOAD = {"action": "parameter_change", "parameter": "governance_sweep_marker", "value": "stress-1"}


def test_execute_posts_signed_body() -> None:
    captured: dict = {}
    with (
        patch("aitbc_cli.commands.governance._get_client", return_value=_fake_client(captured)),
        patch("aitbc_cli.commands.governance._wallet_signer", return_value=(ADDR, PK.to_hex())),
        patch(
            "aitbc_cli.commands.governance._governance_rpc",
            return_value=(_fake_rpc_client({"execution_payload": SEALED_PAYLOAD}), "c"),
        ),
        patch("aitbc_cli.commands.governance._sign_governance_tx", return_value={"signed": True}),
        patch("aitbc_cli.commands.governance.output"),
    ):
        result = CliRunner().invoke(governance, ["execute", "--proposal-id", "prop_2"])
    assert result.exit_code == 0, result.output
    body = captured["json"]
    assert body["caller_address"] == ADDR
    assert _verify(
        ADDR,
        str(body["signature"]),
        {"action": "execute", "proposal_id": "prop_2", "executor_address": ADDR, "timestamp": body["timestamp"]},
    )


def test_execute_signs_sealed_execution_payload() -> None:
    """#1214: the signed EXECUTE payload must carry the PROPOSE-sealed
    execution_payload verbatim — the v13 chain binding rejects without it."""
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
            return_value=(_fake_rpc_client({"execution_payload": SEALED_PAYLOAD}), "c"),
        ),
        patch("aitbc_cli.commands.governance._sign_governance_tx", side_effect=_capture_sign),
        patch("aitbc_cli.commands.governance.output"),
    ):
        result = CliRunner().invoke(governance, ["execute", "--proposal-id", "prop_9"])
    assert result.exit_code == 0, result.output
    assert len(sign_calls) == 1
    signed_payload = sign_calls[0]["payload"]
    assert sign_calls[0]["tx_type"] == "GOVERNANCE_EXECUTE"
    assert signed_payload["execution_payload"] == SEALED_PAYLOAD
    assert signed_payload["proposal_id"] == "prop_9"
    assert signed_payload["executor"] == ADDR


def test_execute_refuses_when_proposal_has_no_sealed_payload() -> None:
    """#1214 refusal path: no sealed execution_payload → abort before signing
    and before any POST — an unbindable EXECUTE must never be relayed."""
    captured: dict = {}
    sign_calls: list[tuple] = []

    def _capture_sign(*a, **k):
        sign_calls.append(a)
        return {"signed": True}

    with (
        patch("aitbc_cli.commands.governance._get_client", return_value=_fake_client(captured)),
        patch("aitbc_cli.commands.governance._wallet_signer", return_value=(ADDR, PK.to_hex())),
        patch(
            "aitbc_cli.commands.governance._governance_rpc",
            return_value=(_fake_rpc_client({"proposal_id": "prop_9", "payload": {"proposal_id": "prop_9"}}), "c"),
        ),
        patch("aitbc_cli.commands.governance._sign_governance_tx", side_effect=_capture_sign),
        patch("aitbc_cli.commands.governance.output"),
    ):
        result = CliRunner().invoke(governance, ["execute", "--proposal-id", "prop_9"])
    assert result.exit_code != 0
    assert "execution_payload" in result.output
    assert sign_calls == []
    assert "path" not in captured


def test_vote_signs_whole_body_and_binds_voter() -> None:
    captured: dict = {}
    with (
        patch("aitbc_cli.commands.governance._get_client", return_value=_fake_client(captured)),
        patch("aitbc_cli.commands.governance._wallet_signer", return_value=(ADDR, PK.to_hex())),
        patch("aitbc_cli.commands.governance._governance_rpc", return_value=(MagicMock(), "c")),
        patch("aitbc_cli.commands.governance._get_governance_account", return_value={"balance": 5}),
        patch("aitbc_cli.commands.governance._sign_governance_tx", return_value={"signed": True}),
        patch("aitbc_cli.commands.governance.output"),
    ):
        result = CliRunner().invoke(governance, ["vote", "--proposal-id", "prop_3", "--vote", "for", "--voter-id", ADDR])
    assert result.exit_code == 0, result.output
    body = captured["json"]
    assert body["voter_id"] == ADDR
    unsigned = {k: v for k, v in body.items() if k != "signature"}
    assert _verify(ADDR, str(body["signature"]), unsigned)


def test_close_without_wallet_posts_no_signature() -> None:
    captured: dict = {}
    with (
        patch("aitbc_cli.commands.governance._get_client", return_value=_fake_client(captured)),
        patch("aitbc_cli.commands.governance._wallet_signer", return_value=None),
        patch("aitbc_cli.commands.governance.output"),
    ):
        result = CliRunner().invoke(governance, ["close", "--proposal-id", "prop_4"])
    assert result.exit_code == 0, result.output
    assert captured["json"] is None


def test_propose_signs_body_and_binds_proposer() -> None:
    captured: dict = {}
    with (
        patch("aitbc_cli.commands.governance._get_client", return_value=_fake_client(captured)),
        patch("aitbc_cli.commands.governance._wallet_signer", return_value=(ADDR, PK.to_hex())),
        patch("aitbc_cli.commands.governance._governance_rpc", return_value=(MagicMock(), "c")),
        patch("aitbc_cli.commands.governance._get_governance_account", return_value={"balance": 5}),
        patch("aitbc_cli.commands.governance._sign_governance_tx", return_value={"signed": True}),
        patch("aitbc_cli.commands.governance.output"),
    ):
        result = CliRunner().invoke(
            governance,
            ["propose", "--title", "t", "--description", "d", "--proposer-id", "profile-name"],
        )
    assert result.exit_code == 0, result.output
    body = captured["json"]
    assert body["proposer_id"] == ADDR
    unsigned = {k: v for k, v in body.items() if k != "signature"}
    assert _verify(ADDR, str(body["signature"]), unsigned)


def test_propose_tx_payload_carries_block_window() -> None:
    """_sign_governance_tx gets the real height + the service's voting window (#770)."""
    captured: dict = {}
    http = MagicMock()
    http.get = lambda *a, **k: {"height": 100}
    with (
        patch("aitbc_cli.commands.governance._get_client", return_value=_fake_client(captured)),
        patch("aitbc_cli.commands.governance._wallet_signer", return_value=(ADDR, PK.to_hex())),
        patch("aitbc_cli.commands.governance._governance_rpc", return_value=(http, "c")),
        patch("aitbc_cli.commands.governance._sign_governance_tx") as sign_tx,
        patch("aitbc_cli.commands.governance.output"),
    ):
        sign_tx.return_value = {"signed": True}
        result = CliRunner().invoke(
            governance,
            ["propose", "--title", "t", "--description", "d", "--proposer-id", "p", "--voting-days", "2"],
        )
    assert result.exit_code == 0, result.output
    payload = sign_tx.call_args.args[5]
    assert payload["voting_starts_block"] == 100
    # The sealed window is the service's voting_period_blocks (7200 in the
    # status mock), not voting-days extrapolated at an assumed block cadence.
    assert payload["voting_ends_block"] == 100 + 7200
    assert payload["proposal_id"].startswith("prop_")
    assert payload["proposer"] == ADDR
    # --voting-days is a wall-clock override only; it must not leak into the
    # sealed block window.
    assert "voting_days" not in payload
    # And it did reach the service body as an explicit wall-clock override.
    assert "voting_ends" in captured["json"]


def test_propose_block_window_uses_service_status_value() -> None:
    """The sealed voting_ends_block tracks whatever the service reports (#770)."""
    captured: dict = {}
    http = MagicMock()
    http.get = lambda *a, **k: {"height": 50}
    with (
        patch(
            "aitbc_cli.commands.governance._get_client",
            return_value=_fake_client(captured, {"voting_period_blocks": 9999, "emergency_voting_period_blocks": 111}),
        ),
        patch("aitbc_cli.commands.governance._wallet_signer", return_value=(ADDR, PK.to_hex())),
        patch("aitbc_cli.commands.governance._governance_rpc", return_value=(http, "c")),
        patch("aitbc_cli.commands.governance._sign_governance_tx") as sign_tx,
        patch("aitbc_cli.commands.governance.output"),
    ):
        sign_tx.return_value = {"signed": True}
        result = CliRunner().invoke(
            governance,
            ["propose", "--title", "t", "--description", "d", "--proposer-id", "p"],
        )
    assert result.exit_code == 0, result.output
    assert sign_tx.call_args.args[5]["voting_ends_block"] == 50 + 9999
    # No --voting-days → no wall-clock override; the service derives it.
    assert "voting_ends" not in captured["json"]


def test_propose_emergency_uses_emergency_window() -> None:
    captured: dict = {}
    http = MagicMock()
    http.get = lambda *a, **k: {"height": 10}
    with (
        patch("aitbc_cli.commands.governance._get_client", return_value=_fake_client(captured)),
        patch("aitbc_cli.commands.governance._wallet_signer", return_value=(ADDR, PK.to_hex())),
        patch("aitbc_cli.commands.governance._governance_rpc", return_value=(http, "c")),
        patch("aitbc_cli.commands.governance._sign_governance_tx") as sign_tx,
        patch("aitbc_cli.commands.governance.output"),
    ):
        sign_tx.return_value = {"signed": True}
        result = CliRunner().invoke(
            governance,
            ["propose", "--title", "t", "--description", "d", "--proposer-id", "p", "--type", "emergency"],
        )
    assert result.exit_code == 0, result.output
    assert sign_tx.call_args.args[5]["voting_ends_block"] == 10 + 3600


def test_propose_refuses_when_status_unreachable() -> None:
    """No fallback to a guessed cadence — the propose must fail (#770)."""
    captured: dict = {}
    client = _fake_client(captured)

    def _boom(*a, **k):
        raise NetworkError("connection refused")

    client.get = _boom
    with (
        patch("aitbc_cli.commands.governance._get_client", return_value=client),
        patch("aitbc_cli.commands.governance._wallet_signer", return_value=(ADDR, PK.to_hex())),
        patch("aitbc_cli.commands.governance._governance_rpc", return_value=(MagicMock(), "c")),
        patch("aitbc_cli.commands.governance._sign_governance_tx") as sign_tx,
        patch("aitbc_cli.commands.governance.output"),
    ):
        result = CliRunner().invoke(
            governance,
            ["propose", "--title", "t", "--description", "d", "--proposer-id", "p"],
        )
    assert result.exit_code != 0
    assert "voting window" in result.output
    sign_tx.assert_not_called()


def test_propose_refuses_when_status_lacks_window() -> None:
    captured: dict = {}
    with (
        patch("aitbc_cli.commands.governance._get_client", return_value=_fake_client(captured, {"status": "operational"})),
        patch("aitbc_cli.commands.governance._wallet_signer", return_value=(ADDR, PK.to_hex())),
        patch("aitbc_cli.commands.governance._governance_rpc", return_value=(MagicMock(), "c")),
        patch("aitbc_cli.commands.governance._sign_governance_tx") as sign_tx,
        patch("aitbc_cli.commands.governance.output"),
    ):
        result = CliRunner().invoke(
            governance,
            ["propose", "--title", "t", "--description", "d", "--proposer-id", "p"],
        )
    assert result.exit_code != 0
    assert "voting_period_blocks" in result.output
    sign_tx.assert_not_called()


def _fake_http(captured: dict):
    http = MagicMock()

    def _post(path, json=None, **kw):
        captured["path"], captured["json"] = path, json
        return {"ok": True}

    http.post = _post
    return http


def _service_reconstructs(model, body: dict) -> dict:
    """What the governance service signs/verifies: model_dump(mode="json")
    minus the signature field — the shape the #1091 gate checks."""
    return {k: v for k, v in model(**body).model_dump(mode="json").items() if k != "signature"}


def _http_answered_network_error(status: int, detail: str | None) -> NetworkError:
    """A ``NetworkError`` wrapping a ``requests.HTTPError`` carrying a
    response — the shape ``AITBCHTTPClient`` produces for a definitive HTTP
    answer (as opposed to a transport failure with no response)."""
    import requests

    response = MagicMock()
    response.status_code = status
    response.json.return_value = {"detail": detail} if detail else {}
    http_error = requests.HTTPError(f"{status} Client Error")
    http_error.response = response
    exc = NetworkError(f"GET request failed: {http_error}")
    exc.__cause__ = http_error
    return exc


def test_proposal_show_surfaces_chain_404_honestly() -> None:
    """#2213: a service-recorded-but-unsealed proposal gets a definitive
    chain-RPC 404 — that is the node's answer, not a network outage."""
    client = MagicMock()
    client.get = MagicMock(side_effect=_http_answered_network_error(404, "No sealed GOVERNANCE_PROPOSE for prop_unsealed"))
    with (
        patch("aitbc_cli.commands.governance._governance_rpc", return_value=(client, "c")),
        patch("aitbc_cli.commands.governance.output"),
    ):
        result = CliRunner().invoke(governance, ["proposal", "show", "--proposal-id", "prop_unsealed"])
    assert result.exit_code != 0
    assert "HTTP 404" in result.output
    assert "No sealed GOVERNANCE_PROPOSE" in result.output
    assert "Network error" not in result.output


def test_proposal_show_transport_failure_stays_network_error() -> None:
    """#2213 counterpart: no response object → still a genuine network error."""
    client = MagicMock()
    client.get = MagicMock(side_effect=NetworkError("connection refused"))
    with (
        patch("aitbc_cli.commands.governance._governance_rpc", return_value=(client, "c")),
        patch("aitbc_cli.commands.governance.output"),
    ):
        result = CliRunner().invoke(governance, ["proposal", "show", "--proposal-id", "prop_x"])
    assert result.exit_code != 0
    assert "Network error" in result.output


def test_ops_stake_signed_body_survives_service_reconstruction() -> None:
    """The signature must verify over the dict the service re-dumps from its
    pydantic model — where Decimal('1000') is the string '1000' (#1133)."""
    from governance_service.main import StakeRequest

    body = {
        "staker_address": ADDR,
        "amount": "1000",
        "lock_period_days": 30,
        "timestamp": 1730000000.0,
    }
    body["signature"] = _sign_body(PK.to_hex(), _service_reconstructs(StakeRequest, body))
    unsigned = _service_reconstructs(StakeRequest, body)
    assert unsigned["amount"] == "1000"
    assert _verify(ADDR, str(body["signature"]), unsigned)


def test_ops_delegate_signed_body_survives_service_reconstruction() -> None:
    from governance_service.main import DelegateRequest

    body = {
        "delegator_address": ADDR,
        "delegate_address": "0x" + "22" * 20,
        "amount": "500",
        "timestamp": 1730000000.0,
    }
    body["signature"] = _sign_body(PK.to_hex(), _service_reconstructs(DelegateRequest, body))
    unsigned = _service_reconstructs(DelegateRequest, body)
    assert _verify(ADDR, str(body["signature"]), unsigned)


def test_ops_stake_posts_signed_body() -> None:
    from aitbc_cli.commands.operations import governance as ops_gov

    captured: dict = {}
    signer = (ADDR, PK.to_hex())
    with (
        patch("aitbc_cli.commands.governance._get_client", return_value=_fake_http(captured)),
        patch("aitbc_cli.commands.governance._wallet_signer", return_value=signer),
        patch("aitbc_cli.commands.operations._wallet_signer", create=True, return_value=signer),
        patch("aitbc_cli.commands.operations.success"),
        patch("aitbc_cli.commands.operations.output"),
    ):
        result = CliRunner().invoke(ops_gov, ["stake", "--address", ADDR, "--amount", "10", "--wallet", "w"])
    assert result.exit_code == 0, result.output
    body = captured["json"]
    # verify over the dict the service reconstructs, not the posted dict itself
    from governance_service.main import StakeRequest

    unsigned = _service_reconstructs(StakeRequest, body)
    assert _verify(ADDR, str(body["signature"]), unsigned)
    assert "timestamp" in unsigned


def test_ops_delegate_signer_must_match_delegator() -> None:
    from aitbc_cli.commands.operations import governance as ops_gov

    other = keys.PrivateKey(b"\x0e" * 32).public_key.to_checksum_address()
    signer = (ADDR, PK.to_hex())
    with (
        patch("aitbc_cli.commands.governance._get_client", return_value=_fake_http({})),
        patch("aitbc_cli.commands.governance._wallet_signer", return_value=signer),
        patch("aitbc_cli.commands.operations._wallet_signer", create=True, return_value=signer),
    ):
        result = CliRunner().invoke(
            ops_gov,
            ["delegate", "--delegator", other, "--delegate", ADDR, "--amount", "1", "--wallet", "w"],
        )
    assert result.exit_code != 0
    assert "does not match" in (result.output + str(result.exception or ""))


# ============================================================================
# #4759: canonical `aitbc governance stake|unstake|voting-power`
#
# The service routes existed but only the deprecated `operations governance`
# group reached them. These pins cover the canonical commands' signed bodies
# against the service's model-dump reconstruction — the exact dict the #1091
# signature gate verifies.
# ============================================================================


def test_stake_posts_signed_body_service_reconstruction() -> None:
    from governance_service.main import StakeRequest

    captured: dict = {}
    with (
        patch("aitbc_cli.commands.governance._get_client", return_value=_fake_http(captured)),
        patch("aitbc_cli.commands.governance._wallet_signer", return_value=(ADDR, PK.to_hex())),
        patch("aitbc_cli.commands.governance.output"),
    ):
        result = CliRunner().invoke(governance, ["stake", "--amount", "100.5", "--days", "7", "--wallet", "w"])
    assert result.exit_code == 0, result.output
    assert captured["path"] == "/v1/governance/stake"
    body = captured["json"]
    # --address omitted → the staker is the signing wallet's address.
    assert body["staker_address"] == ADDR
    assert body["amount"] == "100.5"
    assert body["lock_period_days"] == 7
    unsigned = _service_reconstructs(StakeRequest, body)
    assert _verify(ADDR, str(body["signature"]), unsigned)


def test_stake_address_must_match_wallet() -> None:
    other = keys.PrivateKey(b"\x0f" * 32).public_key.to_checksum_address()
    with (
        patch("aitbc_cli.commands.governance._get_client", return_value=_fake_http({})),
        patch("aitbc_cli.commands.governance._wallet_signer", return_value=(ADDR, PK.to_hex())),
    ):
        result = CliRunner().invoke(governance, ["stake", "--address", other, "--amount", "1", "--wallet", "w"])
    assert result.exit_code != 0
    assert "does not match" in (result.output + str(result.exception or ""))


def test_stake_without_wallet_aborts_before_post() -> None:
    """The service refuses unsigned writes — fail fast client-side instead."""
    captured: dict = {}
    with (
        patch("aitbc_cli.commands.governance._get_client", return_value=_fake_http(captured)),
        patch("aitbc_cli.commands.governance._wallet_signer", return_value=None),
    ):
        result = CliRunner().invoke(governance, ["stake", "--amount", "1"])
    assert result.exit_code != 0
    assert "requires --wallet" in result.output
    assert "path" not in captured


def test_unstake_posts_signed_body_with_null_stake_id() -> None:
    """UnstakeRequest.model_dump always carries ``stake_id`` — null included.
    The posted body must keep the key or the service's reconstruction signs a
    different payload and the #1091 gate 403s."""
    from governance_service.main import UnstakeRequest

    captured: dict = {}
    with (
        patch("aitbc_cli.commands.governance._get_client", return_value=_fake_http(captured)),
        patch("aitbc_cli.commands.governance._wallet_signer", return_value=(ADDR, PK.to_hex())),
        patch("aitbc_cli.commands.governance.output"),
    ):
        result = CliRunner().invoke(governance, ["unstake", "--wallet", "w"])
    assert result.exit_code == 0, result.output
    assert captured["path"] == "/v1/governance/unstake"
    body = captured["json"]
    assert "stake_id" in body and body["stake_id"] is None
    unsigned = _service_reconstructs(UnstakeRequest, body)
    assert "stake_id" in unsigned and unsigned["stake_id"] is None
    assert _verify(ADDR, str(body["signature"]), unsigned)


def test_unstake_with_stake_id_scopes_request() -> None:
    from governance_service.main import UnstakeRequest

    captured: dict = {}
    with (
        patch("aitbc_cli.commands.governance._get_client", return_value=_fake_http(captured)),
        patch("aitbc_cli.commands.governance._wallet_signer", return_value=(ADDR, PK.to_hex())),
        patch("aitbc_cli.commands.governance.output"),
    ):
        result = CliRunner().invoke(governance, ["unstake", "--wallet", "w", "--stake-id", "stake_abc123"])
    assert result.exit_code == 0, result.output
    body = captured["json"]
    assert body["stake_id"] == "stake_abc123"
    unsigned = _service_reconstructs(UnstakeRequest, body)
    assert _verify(ADDR, str(body["signature"]), unsigned)


def test_voting_power_gets_service_path() -> None:
    captured: dict = {}
    client = MagicMock()

    def _get(path, **kw):
        captured["path"] = path
        return {"address": ADDR, "voting_power": "0"}

    client.get = _get
    with (
        patch("aitbc_cli.commands.governance._get_client", return_value=client),
        patch("aitbc_cli.commands.governance.output"),
    ):
        result = CliRunner().invoke(governance, ["voting-power", "--address", ADDR])
    assert result.exit_code == 0, result.output
    assert captured["path"] == f"/v1/governance/voting-power/{ADDR}"


@contextlib.contextmanager
def _propose_patches(captured: dict, sign_calls: list | None = None):
    """Shared patch stack for propose tests: fake service client + wallet +
    chain RPC, capturing the posted body and the signed tx payload."""
    sign_calls = sign_calls if sign_calls is not None else []

    def _capture_sign(http_client, chain_id, private_key, signer_address, tx_type, payload):
        sign_calls.append({"tx_type": tx_type, "payload": payload})
        return {"signed": True}

    with contextlib.ExitStack() as stack:
        stack.enter_context(patch("aitbc_cli.commands.governance._get_client", return_value=_fake_client(captured)))
        stack.enter_context(patch("aitbc_cli.commands.governance._wallet_signer", return_value=(ADDR, PK.to_hex())))
        stack.enter_context(patch("aitbc_cli.commands.governance._governance_rpc", return_value=(MagicMock(), "c")))
        stack.enter_context(patch("aitbc_cli.commands.governance._get_governance_account", return_value={"balance": 5}))
        stack.enter_context(patch("aitbc_cli.commands.governance._sign_governance_tx", side_effect=_capture_sign))
        stack.enter_context(patch("aitbc_cli.commands.governance.output"))
        yield sign_calls


def test_propose_records_and_seals_resolved_execution_payload() -> None:
    """#4767: a non-parameter_change proposal must carry ``action`` in the
    execution_payload — the chain defaults a missing action to
    parameter_change, which the apply step then rejects for missing value.
    The same resolved dict goes to the service record AND the signed tx."""
    captured: dict = {}
    sign_calls: list = []
    with _propose_patches(captured, sign_calls):
        result = CliRunner().invoke(
            governance,
            [
                "propose",
                "--title",
                "t",
                "--description",
                "d",
                "--proposer-id",
                "x",
                "--type",
                "general",
                "--params",
                '{"note": "hi"}',
            ],
        )
    assert result.exit_code == 0, result.output
    expected = {"note": "hi", "action": "general"}
    assert captured["json"]["execution_payload"] == expected
    assert sign_calls[0]["payload"]["execution_payload"] == expected


def test_propose_parameter_change_payload_passes_through() -> None:
    """parameter_change keeps the caller's schema — no action is injected;
    the chain reads a missing action as parameter_change anyway."""
    captured: dict = {}
    sign_calls: list = []
    with _propose_patches(captured, sign_calls):
        result = CliRunner().invoke(
            governance,
            [
                "propose",
                "--title",
                "t",
                "--description",
                "d",
                "--proposer-id",
                "x",
                "--params",
                '{"parameter": "p", "value": "v"}',
            ],
        )
    assert result.exit_code == 0, result.output
    assert captured["json"]["execution_payload"] == {"parameter": "p", "value": "v"}
    assert "action" not in sign_calls[0]["payload"]["execution_payload"]


def test_propose_parameter_change_without_value_warns() -> None:
    """A parameter_change payload with no ``value`` key seals fine but the
    chain rejects the later EXECUTE — warn at propose time instead."""
    captured: dict = {}
    with _propose_patches(captured):
        result = CliRunner().invoke(
            governance,
            ["propose", "--title", "t", "--description", "d", "--proposer-id", "x"],
        )
    assert result.exit_code == 0, result.output
    assert "no 'value' key" in result.output
