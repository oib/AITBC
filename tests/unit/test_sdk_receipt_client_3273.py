"""#3273 — aitbc-sdk receipt attestation semantics + client gaps.

Four defects from the audit:

1. ``ReceiptVerification.verified`` required *every* coordinator
   attestation to validate while the docstring promised "at least one" —
   an extra untrusted or malformed attestation sank an otherwise good
   receipt. Now ``any()``: endorsements are additive.
2. ``_verify_signature`` read ``signature["algorithm"]`` while
   ``aitbc_crypto.ReceiptSigner`` writes ``"alg"`` — the reported
   algorithm was always the default.
3. ``aitbc_sdk.errors`` defined a private hierarchy unrelated to
   ``aitbc_errors`` — ``except aitbc_errors.NetworkError`` missed SDK
   connection failures.
4. ``CoordinatorAPIClient.get_grant_summary`` bypassed the SDK error
   mapping every other method uses, and ``WalletClient`` was bound to
   the coordinator base URL even though wallet routes live on the
   wallet daemon — ``wallet_url``/``wallet_api_key`` now bind it
   separately.

The worktree ``aitbc_sdk`` package is loaded by path: the venv's
editable install points at the main checkout, which lags this branch
until merge.
"""

from __future__ import annotations

import base64
import importlib.util
import sys
from pathlib import Path

import pytest
from aitbc_crypto.signing import ReceiptSigner
from nacl.signing import SigningKey

REPO_ROOT = Path(__file__).resolve().parents[2]
SDK_PKG = REPO_ROOT / "packages/py/aitbc-sdk/src/aitbc_sdk"


@pytest.fixture()
def sdk():
    """Load aitbc_sdk from the worktree src, shadowing the installed copy."""
    saved = {k: sys.modules[k] for k in list(sys.modules) if k == "aitbc_sdk" or k.startswith("aitbc_sdk.")}
    for k in list(saved):
        sys.modules.pop(k)
    spec = importlib.util.spec_from_file_location(
        "aitbc_sdk", SDK_PKG / "__init__.py", submodule_search_locations=[str(SDK_PKG)]
    )
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules["aitbc_sdk"] = mod
    spec.loader.exec_module(mod)
    yield mod
    for k in [k for k in sys.modules if k == "aitbc_sdk" or k.startswith("aitbc_sdk.")]:
        sys.modules.pop(k)
    sys.modules.update(saved)


def _mod(sdk, name: str):
    """Import a worktree submodule (sdk.__getattr__ only covers the
    public lazy exports, not bare submodule names)."""
    return importlib.import_module(f"aitbc_sdk.{name}")


def _key_id(key: SigningKey) -> str:
    return base64.urlsafe_b64encode(key.verify_key.encode()).rstrip(b"=").decode()


def _payload() -> dict:
    return {
        "version": "1.0",
        "receipt_id": "rcpt-1",
        "job_id": "job-1",
        "provider": "miner-1",
        "client": "client-1",
        "units": 1.0,
        "unit_type": "gpu_seconds",
        "started_at": 1700000000,
        "completed_at": 1700000005,
    }


def _signed_receipt(sdk, payload: dict, signer_key: SigningKey, coord_keys: list[SigningKey]) -> dict:
    receipt = dict(payload)
    receipt["signature"] = ReceiptSigner(signer_key.encode()).sign(payload)
    bare = {k: v for k, v in receipt.items() if k not in {"signature", "attestations"}}
    receipt["attestations"] = [ReceiptSigner(k.encode()).sign(bare) for k in coord_keys]
    return receipt


def test_extra_untrusted_attestation_does_not_sink_receipt(sdk) -> None:
    """The audit case: one valid attestation + one garbage attestation
    must still verify — docstring says at least one."""
    miner_key = SigningKey.generate()
    coord_key = SigningKey.generate()
    garbage_key = SigningKey.generate()
    receipt = _signed_receipt(sdk, _payload(), miner_key, [coord_key])
    # Forge an attestation over different bytes with an unrelated key.
    bad = dict(ReceiptSigner(garbage_key.encode()).sign({"forged": True}))
    receipt["attestations"].append(bad)

    result = _mod(sdk, "receipts").verify_receipt(
        receipt,
        trusted_miner_key_ids={_key_id(miner_key)},
        trusted_coordinator_key_ids={_key_id(coord_key)},
    )
    assert result.verified is True


def test_all_invalid_attestations_still_fail(sdk) -> None:
    miner_key = SigningKey.generate()
    coord_key = SigningKey.generate()
    other_key = SigningKey.generate()
    receipt = _signed_receipt(sdk, _payload(), miner_key, [other_key])

    result = _mod(sdk, "receipts").verify_receipt(
        receipt,
        trusted_miner_key_ids={_key_id(miner_key)},
        trusted_coordinator_key_ids={_key_id(coord_key)},
    )
    assert result.verified is False


def test_self_signed_without_attestation_still_fails(sdk) -> None:
    miner_key = SigningKey.generate()
    receipt = dict(_payload())
    receipt["signature"] = ReceiptSigner(miner_key.encode()).sign(_payload())
    result = _mod(sdk, "receipts").verify_receipt(
        receipt,
        trusted_miner_key_ids={_key_id(miner_key)},
        trusted_coordinator_key_ids={_key_id(SigningKey.generate())},
    )
    assert result.verified is False


def test_signature_validation_reads_alg(sdk) -> None:
    """ReceiptSigner writes "alg"; a conflicting "algorithm" key must
    not win the reported algorithm."""
    miner_key = SigningKey.generate()
    coord_key = SigningKey.generate()
    receipt = _signed_receipt(sdk, _payload(), miner_key, [coord_key])
    receipt["signature"]["algorithm"] = "Bogus"
    receipt["attestations"][0]["algorithm"] = "Bogus"

    result = _mod(sdk, "receipts").verify_receipt(
        receipt,
        trusted_miner_key_ids={_key_id(miner_key)},
        trusted_coordinator_key_ids={_key_id(coord_key)},
    )
    assert result.miner_signature.algorithm == "Ed25519"
    assert result.coordinator_attestations[0].algorithm == "Ed25519"


def test_sdk_errors_subclass_aitbc_errors(sdk) -> None:
    import aitbc_errors

    assert issubclass(_mod(sdk, "errors").AITBCError, aitbc_errors.AITBCError)
    assert issubclass(_mod(sdk, "errors").AITBCConnectionError, aitbc_errors.NetworkError)
    assert issubclass(_mod(sdk, "errors").AITBCRateLimitError, aitbc_errors.RateLimitError)


def test_get_grant_summary_maps_errors(sdk, monkeypatch) -> None:
    import aitbc_errors

    client = _mod(sdk, "client").CoordinatorAPIClient("http://coord.invalid")

    def _raise_rate(*a, **k):
        raise aitbc_errors.RateLimitError("slow down")

    def _raise_net(*a, **k):
        raise aitbc_errors.NetworkError("unreachable")

    monkeypatch.setattr(client._http, "get", _raise_rate)
    with pytest.raises(_mod(sdk, "errors").AITBCRateLimitError):
        client.get_grant_summary("g1")
    monkeypatch.setattr(client._http, "get", _raise_net)
    with pytest.raises(_mod(sdk, "errors").AITBCConnectionError):
        client.get_grant_summary("g1")


def test_wallet_client_binds_daemon_url(sdk) -> None:
    client = _mod(sdk, "client").CoordinatorAPIClient(
        "http://coord.invalid",
        api_key="coord-key",
        wallet_url="http://wallet.invalid:8400",
        wallet_api_key="wallet-key",
    )
    assert client.wallet._http.base_url == "http://wallet.invalid:8400"
    assert client.wallet._http.headers.get("X-Api-Key") == "wallet-key"
    assert client.registry._http.base_url == "http://coord.invalid"
    assert client.registry._http.headers.get("X-Api-Key") == "coord-key"
    assert client._wallet_http is not client._http
    client.close()


def test_wallet_client_defaults_to_shared_http(sdk) -> None:
    client = _mod(sdk, "client").CoordinatorAPIClient("http://coord.invalid")
    assert client.wallet._http is client._http
    client.close()
