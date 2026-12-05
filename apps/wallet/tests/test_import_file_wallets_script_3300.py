"""#3300 pins: scripts/import_file_wallets.py parser parity with main.py.

The script still used ``.lstrip("0x")`` — which strips a *set* of chars, so
every key whose hex starts with a 0 nibble (~1 in 16) was corrupted before
base64; encrypted ``private_key`` dicts counted failed; and it imported the
sell-escrow slot main.py deliberately skips. These pins hold the ported
parser: literal-prefix strip, decrypt-via-file-passwords, escrow exclusion.
"""

from __future__ import annotations

import base64
import importlib.util
import json
from pathlib import Path

import pytest

SCRIPT_PATH = Path(__file__).resolve().parents[1] / "scripts" / "import_file_wallets.py"

_HEX_KEY = "0011" * 16  # 32 bytes, leading zero nibbles — the lstrip casualty


class _Resp:
    def __init__(self, status_code: int = 201, payload: dict | None = None, text: str = ""):
        self.status_code = status_code
        self._payload = payload or {}
        self.text = text

    def json(self):
        return self._payload

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"http {self.status_code}")


@pytest.fixture
def script(tmp_path, monkeypatch):
    """Load the script module with its env contract satisfied."""
    monkeypatch.setenv("WALLET_IMPORT_PASSWORD", "import-pw-123!")
    monkeypatch.setenv("WALLET_DIR", str(tmp_path))
    monkeypatch.setenv("SELL_ESCROW_WALLET_PATH", str(tmp_path / "ait-sell-escrow.json"))
    monkeypatch.setenv("WALLET_FILE_PASSWORD", "file-pw-456!")
    monkeypatch.delenv("AITBC_WALLET_PASSWORD", raising=False)

    posts: list[dict] = []

    def fake_get(url, **kwargs):
        if url.endswith("/health"):
            return _Resp(200, {"status": "ok"})
        return _Resp(200, {"items": []})

    # httpx kwarg name

    def fake_post(url, json=None, **kwargs):  # noqa: A002
        posts.append({"url": url, "json": json})
        return _Resp(201, {"wallet": {"wallet_id": (json or {}).get("wallet_id")}})

    monkeypatch.setattr("httpx.get", fake_get)
    monkeypatch.setattr("httpx.post", fake_post)

    spec = importlib.util.spec_from_file_location("import_file_wallets_under_test", SCRIPT_PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod, posts


def _write_wallet(directory: Path, name: str, private_key, wallet_id: str = "w1") -> Path:
    path = directory / name
    path.write_text(
        json.dumps({"wallet_id": wallet_id, "address": "0xabc", "private_key": private_key, "chain_id": "test-chain"})
    )
    return path


class TestKeyParsing:
    def test_leading_zero_nibbles_survive_0x_prefix(self, script, tmp_path):
        mod, posts = script
        wallet = _write_wallet(tmp_path, "a.json", "0x" + _HEX_KEY)
        assert mod._import_wallet_file(wallet, set()) == "imported"
        sent = base64.b64decode(posts[0]["json"]["secret_key"])
        assert sent == bytes.fromhex(_HEX_KEY)

    def test_leading_zero_nibbles_survive_without_prefix(self, script, tmp_path):
        mod, posts = script
        wallet = _write_wallet(tmp_path, "b.json", _HEX_KEY, wallet_id="w2")
        assert mod._import_wallet_file(wallet, set()) == "imported"
        sent = base64.b64decode(posts[0]["json"]["secret_key"])
        assert sent == bytes.fromhex(_HEX_KEY)

    def test_0X_uppercase_prefix_stripped(self, script, tmp_path):
        mod, posts = script
        wallet = _write_wallet(tmp_path, "c.json", "0X" + _HEX_KEY, wallet_id="w3")
        assert mod._import_wallet_file(wallet, set()) == "imported"
        sent = base64.b64decode(posts[0]["json"]["secret_key"])
        assert sent == bytes.fromhex(_HEX_KEY)


class TestEncryptedKeys:
    def test_encrypted_private_key_decrypts(self, script, tmp_path):
        from aitbc.security.encryption import encrypt_value

        mod, posts = script
        enc = encrypt_value("0x" + _HEX_KEY, "file-pw-456!")
        wallet = _write_wallet(tmp_path, "enc.json", enc, wallet_id="enc1")
        assert mod._import_wallet_file(wallet, set()) == "imported"
        sent = base64.b64decode(posts[0]["json"]["secret_key"])
        assert sent == bytes.fromhex(_HEX_KEY)

    def test_undecryptable_key_fails_without_post(self, script, tmp_path):
        from aitbc.security.encryption import encrypt_value

        mod, posts = script
        enc = encrypt_value("0x" + _HEX_KEY, "no-such-password")
        wallet = _write_wallet(tmp_path, "badenc.json", enc, wallet_id="enc2")
        assert mod._import_wallet_file(wallet, set()) == "failed"
        assert posts == []

    def test_non_string_private_key_fails(self, script, tmp_path):
        mod, posts = script
        wallet = _write_wallet(tmp_path, "num.json", 12345, wallet_id="num1")
        assert mod._import_wallet_file(wallet, set()) == "failed"
        assert posts == []


class TestEscrowExclusion:
    def test_sell_escrow_file_is_not_imported(self, script, tmp_path):
        mod, posts = script
        _write_wallet(tmp_path, "ait-sell-escrow.json", "0x" + _HEX_KEY, wallet_id="escrow")
        _write_wallet(tmp_path, "normal.json", "0x" + _HEX_KEY, wallet_id="normal")
        mod.import_wallets()
        ids = [p["json"]["wallet_id"] for p in posts]
        assert ids == ["normal"]

    def test_409_duplicate_counts_skipped(self, script, tmp_path, monkeypatch):
        mod, posts = script
        monkeypatch.setattr(
            "httpx.post", lambda url, json=None, **kw: _Resp(409, text='{"detail":{"reason":"wallet_exists"}}')
        )
        wallet = _write_wallet(tmp_path, "dup.json", "0x" + _HEX_KEY, wallet_id="dup1")
        assert mod._import_wallet_file(wallet, set()) == "skipped"
