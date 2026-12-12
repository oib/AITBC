"""Regression coverage for wallet file auto-import exclusions."""

import json
import logging
import os
import tempfile
from pathlib import Path

import httpx
import pytest

_API_KEY_DIR = tempfile.TemporaryDirectory(prefix="wallet-import-api-keys-")
os.environ.setdefault("API_KEY_STORAGE_PATH", str(Path(_API_KEY_DIR.name) / "api_keys.json"))

from wallet_app import main as wallet_main  # noqa: E402


class _Response:
    def __init__(self, status_code: int = 200, payload: dict | None = None, text: str = ""):
        self.status_code = status_code
        self._payload = payload or {}
        self.text = text

    def json(self):
        return self._payload


class _DaemonClient:
    def __init__(self, calls: dict[str, list]):
        self._calls = calls

    async def __aenter__(self):
        return self

    async def __aexit__(self, _exc_type, _exc, _tb):
        return False

    async def get(self, url: str):
        self._calls["get"].append(url)
        return _Response(payload={"items": []})

    async def post(self, url: str, json: dict):
        self._calls["post"].append((url, json))
        return _Response(status_code=201)


@pytest.mark.asyncio
async def test_sell_escrow_slot_skipped_by_file_wallet_import(tmp_path: Path, monkeypatch, caplog):
    escrow_file = tmp_path / "ait-sell-escrow.json"
    escrow_file.write_text(
        json.dumps(
            {
                "address": "0x" + "33" * 20,
                "private_key": {"ciphertext": "credential-slot"},
            }
        )
    )
    shop_file = tmp_path / "shop.json"
    shop_file.write_text(
        json.dumps(
            {
                "wallet_id": "shop",
                "address": "0x" + "44" * 20,
                "private_key": "11" * 32,
                "chain_id": "ait-testnet",
            }
        )
    )

    calls: dict[str, list] = {"get": [], "post": []}
    monkeypatch.setattr(httpx, "AsyncClient", lambda *args, **kwargs: _DaemonClient(calls))
    monkeypatch.setenv("WALLET_DIR", str(tmp_path))
    monkeypatch.setenv("WALLET_IMPORT_PASSWORD", "test-import-password")
    monkeypatch.setenv("SELL_ESCROW_WALLET_PATH", str(escrow_file))

    with caplog.at_level(logging.WARNING):
        await wallet_main._import_file_wallets()

    assert calls["get"][-1] == "http://127.0.0.1:8108/v1/wallets"
    assert calls["get"][0] == "http://127.0.0.1:8108/health"
    assert len(calls["post"]) == 1
    url, payload = calls["post"][0]
    assert url == "http://127.0.0.1:8108/v1/wallets"
    assert payload["wallet_id"] == "shop"
    assert "ait-sell-escrow.json" not in caplog.text
    assert "failed to decrypt private_key dict" not in caplog.text


class _FlakyDaemonClient:
    """Daemon stand-in: /health fails ``health_failures`` times first, then
    200; /v1/wallets answers ``wallets_status``; POSTs always 201."""

    def __init__(self, calls: dict[str, list], health_failures: int = 0, wallets_status: int = 200):
        self._calls = calls
        self._health_failures = health_failures
        self._wallets_status = wallets_status

    async def __aenter__(self):
        return self

    async def __aexit__(self, _exc_type, _exc, _tb):
        return False

    async def get(self, url: str):
        self._calls["get"].append(url)
        if url.endswith("/health"):
            if self._health_failures > 0:
                self._health_failures -= 1
                return _Response(status_code=503)
            return _Response(status_code=200)
        return _Response(status_code=self._wallets_status, payload={"items": []})

    async def post(self, url: str, json: dict):
        self._calls["post"].append((url, json))
        return _Response(status_code=201)


@pytest.mark.asyncio
async def test_file_import_targets_configured_bind_port(tmp_path: Path, monkeypatch):
    """#3297: WALLET_BIND_PORT overrides the default — imports must hit the
    port the service actually bound, not hardcoded :8108."""
    wallet_file = tmp_path / "shop.json"
    wallet_file.write_text(json.dumps({"wallet_id": "shop", "private_key": "11" * 32, "chain_id": "ait-testnet"}))

    calls: dict[str, list] = {"get": [], "post": []}
    monkeypatch.setattr(httpx, "AsyncClient", lambda *a, **k: _FlakyDaemonClient(calls))
    monkeypatch.setenv("WALLET_DIR", str(tmp_path))
    monkeypatch.setenv("WALLET_IMPORT_PASSWORD", "test-import-password")
    monkeypatch.setenv("WALLET_BIND_PORT", "9999")

    await wallet_main._import_file_wallets()

    assert calls["post"][0][0] == "http://127.0.0.1:9999/v1/wallets"


@pytest.mark.asyncio
async def test_genesis_import_waits_for_daemon_readiness(tmp_path: Path, monkeypatch, caplog):
    """#3297: the genesis import used to fire once at :8108 during lifespan
    and never retry — now it waits on /health like the file import."""
    node_env = tmp_path / "node.env"
    node_env.write_text("GENESIS_PRIVATE_KEY=" + "11" * 32 + "\nGENESIS_ADDRESS=0x" + "22" * 20 + "\nCHAIN_ID=ait-testnet\n")

    calls: dict[str, list] = {"get": [], "post": []}
    monkeypatch.setattr(httpx, "AsyncClient", lambda *a, **k: _FlakyDaemonClient(calls, health_failures=2))
    monkeypatch.setenv("AITBC_NODE_ENV_FILE", str(node_env))
    monkeypatch.setenv("WALLET_IMPORT_PASSWORD", "test-import-password")

    with caplog.at_level(logging.INFO):
        await wallet_main._import_genesis_wallet_from_env()

    assert calls["post"] and calls["post"][0][1]["wallet_id"] == "genesis"
    assert calls["post"][0][0] == "http://127.0.0.1:8108/v1/wallets"
    # Two failed health probes before the import went through.
    assert sum(1 for u in calls["get"] if u.endswith("/health")) == 3


@pytest.mark.asyncio
async def test_file_import_auth_failure_is_logged(tmp_path: Path, monkeypatch, caplog):
    """#3297: a 401 on the wallet list used to read as 'nothing to import'
    and every POST failed silently — the abort must be logged."""
    wallet_file = tmp_path / "shop.json"
    wallet_file.write_text(json.dumps({"wallet_id": "shop", "private_key": "11" * 32, "chain_id": "ait-testnet"}))

    calls: dict[str, list] = {"get": [], "post": []}
    monkeypatch.setattr(httpx, "AsyncClient", lambda *a, **k: _FlakyDaemonClient(calls, wallets_status=401))
    monkeypatch.setenv("WALLET_DIR", str(tmp_path))
    monkeypatch.setenv("WALLET_IMPORT_PASSWORD", "test-import-password")

    with caplog.at_level(logging.WARNING):
        await wallet_main._import_file_wallets()

    assert calls["post"] == [], "no POSTs may be attempted after a failed wallet list"
    assert "wallet list failed" in caplog.text
    assert "401" in caplog.text


@pytest.mark.asyncio
async def test_wallet_import_exclude_skips_direct_consumption_files(tmp_path: Path, monkeypatch, caplog):
    """#4592: WALLET_IMPORT_EXCLUDE keeps directly-consumed key files
    (ops-signer/bridge/stress drops) out of the daemon auto-import set, so
    they no longer warn on every restart; non-excluded files still import."""
    excluded_by_name = tmp_path / "ops.json"
    excluded_by_name.write_text(
        json.dumps(
            {
                "wallet_id": "ops",
                "address": "0x" + "55" * 20,
                "private_key": {"ciphertext": "ops-signer-slot"},
            }
        )
    )
    excluded_by_stem = tmp_path / "sepolia.json"
    excluded_by_stem.write_text(
        json.dumps(
            {
                "wallet_id": "sepolia",
                "address": "0x" + "66" * 20,
                "private_key": {"ciphertext": "bridge-slot"},
            }
        )
    )
    importable = tmp_path / "agentbuyer.json"
    importable.write_text(
        json.dumps(
            {
                "wallet_id": "agentbuyer",
                "address": "0x" + "77" * 20,
                "private_key": "22" * 32,
                "chain_id": "ait-testnet",
            }
        )
    )

    calls: dict[str, list] = {"get": [], "post": []}
    monkeypatch.setattr(httpx, "AsyncClient", lambda *args, **kwargs: _DaemonClient(calls))
    monkeypatch.setenv("WALLET_DIR", str(tmp_path))
    monkeypatch.setenv("WALLET_IMPORT_PASSWORD", "test-import-password")
    monkeypatch.setenv("SELL_ESCROW_WALLET_PATH", str(tmp_path / "ait-sell-escrow.json"))
    monkeypatch.setenv("WALLET_IMPORT_EXCLUDE", "ops.json, sepolia")

    with caplog.at_level(logging.WARNING):
        await wallet_main._import_file_wallets()

    assert len(calls["post"]) == 1
    url, payload = calls["post"][0]
    assert payload["wallet_id"] == "agentbuyer"
    assert "ops.json" not in caplog.text
    assert "sepolia.json" not in caplog.text
    assert "failed to decrypt private_key dict" not in caplog.text
