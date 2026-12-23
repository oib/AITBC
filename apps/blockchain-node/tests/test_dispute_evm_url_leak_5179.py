"""#5179 pins: the EVM-agreement gate never leaks the endpoint's path or
query into caller-visible answers or logs (AUDIT-BN-DISPUTE-RPC-URL-SHOWN-1).

Hosted EVM providers encode the access key in the URL path (``/v3/<key>``)
or userinfo. Pre-fix the unreachable-endpoint answer returned the full URL
verbatim to any caller — a wallet created seconds earlier, no funds, no
part in anything — and the failure log line embedded it again inside the
exception text. Done-when: no answer and no log line contains the path or
the query of the address; the log keeps the host name only.
"""

from __future__ import annotations

import logging

import pytest
from unittest.mock import MagicMock, patch

from aitbc_chain.rpc import dispute_resolution_service as svc_mod

KEYED_URL = "https://mainnet.infura.io/v3/made-up-project-key-1234567890"
USERINFO_URL = "https://keyuser:secretpass@eth.example.com:8545/rpc"
SECRET_BITS = ("made-up-project-key-1234567890", "v3", "keyuser", "secretpass", "/rpc")


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for var in ("AITBC_DISPUTE_ARBITRATORS", "AITBC_DISPUTE_AGREEMENT_RPC_URL", "AITBC_DISPUTE_AGREEMENT_CONTRACT"):
        monkeypatch.delenv(var, raising=False)


def _gate_answer(monkeypatch, url: str, w3):
    monkeypatch.setenv("AITBC_DISPUTE_AGREEMENT_RPC_URL", url)
    monkeypatch.setenv("AITBC_DISPUTE_AGREEMENT_CONTRACT", "0x" + "11" * 20)
    with patch("web3.Web3", return_value=w3):
        return svc_mod.DisputeResolutionService._verify_evm_agreement(1, "0xcaller", "0xrespondent")


# ---------------------------------------------------------------- defect pins


def test_unreachable_endpoint_answer_carries_no_url_parts(monkeypatch):
    """Defect: the 503 answer must not contain the path or the query — the
    caller is any wallet, the key must never reach it."""
    w3 = MagicMock()
    w3.is_connected.return_value = False
    answer = _gate_answer(monkeypatch, KEYED_URL, w3)
    assert answer is not None
    for secret in ("made-up-project-key-1234567890", "v3"):
        assert secret not in answer, f"answer leaks: {secret}"
    assert "infura" not in answer.lower(), "the host itself does not belong in the caller answer"


def test_userinfo_url_never_leaks_credentials(monkeypatch):
    """Defect variant: userinfo-style credentials in the URL are exactly as
    sensitive as path keys — same refusal."""
    w3 = MagicMock()
    w3.is_connected.return_value = False
    answer = _gate_answer(monkeypatch, USERINFO_URL, w3)
    assert answer is not None
    for secret in ("keyuser", "secretpass", "/rpc"):
        assert secret not in answer, f"answer leaks: {secret}"


def test_failure_log_line_carries_no_path_or_query(monkeypatch, caplog):
    """Defect: the exception path logs the failure — requests/web3 errors
    embed the full URL in their message text, so the log must be built
    from sanitized parts, not the raw exception."""
    w3 = MagicMock()
    w3.is_connected.return_value = True
    w3.eth.call.side_effect = ValueError(f"403 Client Error: Forbidden for url: {KEYED_URL}")
    with caplog.at_level(logging.WARNING):
        answer = _gate_answer(monkeypatch, KEYED_URL, w3)
    assert answer is not None
    logged = "\n".join(r.getMessage() for r in caplog.records)
    for secret in ("made-up-project-key-1234567890", "v3"):
        assert secret not in logged, f"log leaks: {secret}"


def test_log_keeps_hostname_for_diagnosis(monkeypatch, caplog):
    """The suggested direction: the log uses the host name — diagnostic
    value is preserved without the secret parts."""
    w3 = MagicMock()
    w3.is_connected.return_value = True
    w3.eth.call.side_effect = ValueError("connection refused")
    with caplog.at_level(logging.WARNING):
        _gate_answer(monkeypatch, KEYED_URL, w3)
    logged = "\n".join(r.getMessage() for r in caplog.records)
    assert "mainnet.infura.io" in logged


# ---------------------------------------------------------------- control pins


def test_gate_disabled_returns_none(monkeypatch):
    """Control: an unconfigured gate stays open exactly as before."""
    assert svc_mod.DisputeResolutionService._verify_evm_agreement(1, "0xa", "0xb") is None


def test_successful_verification_unaffected(monkeypatch):
    """Control: the happy path is untouched — a well-formed agreement still
    verifies to None (accepted)."""
    from eth_abi import encode
    from eth_utils import to_checksum_address

    provider = to_checksum_address("0x" + "ab" * 20)
    consumer = to_checksum_address("0x" + "cd" * 20)
    payload = encode(svc_mod._AGREEMENT_HEAD_TYPES, [0, provider, consumer, 3600, 10**18, 0, 3600, 0, 0])
    w3 = MagicMock()
    w3.is_connected.return_value = True
    w3.eth.call.return_value = payload
    with patch("web3.Web3", return_value=w3):
        monkeypatch.setenv("AITBC_DISPUTE_AGREEMENT_RPC_URL", KEYED_URL)
        monkeypatch.setenv("AITBC_DISPUTE_AGREEMENT_CONTRACT", "0x" + "11" * 20)
        assert svc_mod.DisputeResolutionService._verify_evm_agreement(1, provider, consumer) is None
