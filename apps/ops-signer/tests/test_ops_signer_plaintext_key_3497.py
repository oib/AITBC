"""#3497 pins — ops-signer refuses plaintext wallet keys.

``_load_wallet`` accepted a wallet whose ``private_key`` was a bare hex
string, silently degrading the "password only via the systemd credential"
design into a plaintext key file — the exact shape hub1 was running as
root. The signer must refuse non-encrypted key material loudly.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

import aitbc_ops_signer.signer as signer_mod
from aitbc_ops_signer.signer import _load_wallet, _private_key


def _wallet(tmp_path: Path, priv: Any) -> Path:
    w = tmp_path / "ops.json"
    w.write_text(json.dumps({"address": "0x" + "11" * 20, "private_key": priv}))
    return w


def test_plaintext_hex_key_refused(tmp_path: Path):
    w = _wallet(tmp_path, "0x" + "22" * 32)
    with pytest.raises(ValueError, match="not encrypted"):
        _load_wallet(w, "pw")


def test_plaintext_key_without_0x_refused(tmp_path: Path):
    w = _wallet(tmp_path, "22" * 32)
    with pytest.raises(ValueError, match="not encrypted"):
        _load_wallet(w, "pw")


def test_missing_and_non_string_key_refused(tmp_path: Path):
    w = tmp_path / "ops.json"
    w.write_text(json.dumps({"address": "0xS"}))
    with pytest.raises(ValueError, match="not encrypted"):
        _load_wallet(w, "pw")
    w.write_text(json.dumps({"address": "0xS", "private_key": 12345}))
    with pytest.raises(ValueError, match="not encrypted"):
        _load_wallet(w, "pw")
    w.write_text(json.dumps({"address": "0xS", "private_key": None}))
    with pytest.raises(ValueError, match="not encrypted"):
        _load_wallet(w, "pw")


def test_encrypted_dict_still_decrypts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    import aitbc.security.encryption as enc

    seen: dict[str, Any] = {}

    def fake_decrypt(blob: Any, password: str) -> str:
        seen["blob"] = blob
        seen["password"] = password
        return "0x" + "33" * 32

    monkeypatch.setattr(enc, "decrypt_value", fake_decrypt)
    blob = {"encrypted_data": "…", "salt": "…", "algorithm": "PBKDF2-SHA256-Fernet"}
    w = _wallet(tmp_path, blob)
    data = _load_wallet(w, "s3cret")
    assert seen == {"blob": blob, "password": "s3cret"}
    assert data["private_key"] == "0x" + "33" * 32
    # And the decrypted hex still derives a usable key object.
    _private_key(data)


def test_sign_and_send_never_reaches_plaintext_wallet(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """End-to-end: a plaintext-key wallet fails before any node contact."""
    from aitbc_ops_signer.config import Config
    from aitbc_ops_signer.signer import Signer

    w = _wallet(tmp_path, "0x" + "22" * 32)
    cfg = Config(wallet_path=str(w), credential_file=str(tmp_path / "cred"))
    monkeypatch.setattr(signer_mod, "_credential_password", lambda _p: "pw")

    class _NoHTTP:
        def get(self, *a, **k):  # pragma: no cover - must never be called
            raise AssertionError("node contacted despite unusable wallet")

        def post(self, *a, **k):  # pragma: no cover
            raise AssertionError("node contacted despite unusable wallet")

    signer = Signer(cfg, http_factory=lambda: _NoHTTP())
    with pytest.raises(ValueError, match="not encrypted"):
        signer.sign_and_send(to="0x" + "44" * 20, amount_units=1)
