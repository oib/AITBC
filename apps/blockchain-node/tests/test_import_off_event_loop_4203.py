"""#4203: document-path chain import must not run on the event loop.

#4075 moved the streamed import into ``asyncio.to_thread`` but left
``_import_chain_data`` — the whole wipe+insert plus #4174's blocking
sqlite-lock ``time.sleep`` backoff — running on the event loop in both
``import_chain`` and ``force_sync``'s document fallback. These pins spy on
the thread ``_import_chain_data`` executes on and require it to differ from
the test's (event-loop) thread.
"""

import hashlib
import json
import secrets
import threading
from contextlib import contextmanager
from datetime import UTC, datetime
from unittest.mock import AsyncMock, Mock

import pytest
from aitbc_chain.config import settings
from aitbc_chain.metadata import chain_metadata
from aitbc_chain.rpc import sync as rpc_sync
from aitbc_chain.rpc import utils as rpc_utils
from eth_account import Account as EthAccount
from eth_keys import keys
from eth_utils import keccak
from sqlmodel import Session, create_engine


def _hex(value: str) -> str:
    return "0x" + hashlib.sha256(value.encode()).hexdigest()


@pytest.fixture(autouse=True)
def _isolated_nonce_store(tmp_path, monkeypatch):
    db_path = tmp_path / "admin_nonces.db"
    monkeypatch.setattr(rpc_utils, "_nonce_db_path", lambda: db_path)
    return db_path


@pytest.fixture
def admin_signer(monkeypatch):
    admin = EthAccount.create()
    monkeypatch.setattr(settings, "bridge_admin_addresses", admin.address.lower())

    def _sign(payload: dict, **overrides) -> dict:
        payload.setdefault("issued_at", datetime.now(UTC).isoformat())
        payload.setdefault("nonce", secrets.token_hex(16))
        payload.setdefault("target_chain_id", settings.chain_id or "ait-mainnet")
        for key, value in overrides.items():
            if value is None:
                payload.pop(key, None)
            else:
                payload[key] = value
        payload["admin_address"] = admin.address.lower()
        message = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
        pk = keys.PrivateKey(admin.key)
        payload["admin_signature"] = pk.sign_msg_hash(keccak(message)).to_hex()
        return payload

    return _sign


@pytest.fixture
def isolated_engine(tmp_path, monkeypatch):
    db_path = tmp_path / "test_import_loop.db"
    engine = create_engine(f"sqlite:///{db_path}", echo=False)
    chain_metadata.create_all(engine)

    @contextmanager
    def _session_scope(*args, **kwargs):
        with Session(engine) as session:
            yield session

    monkeypatch.setattr(rpc_sync, "session_scope", _session_scope)
    try:
        yield engine
    finally:
        engine.dispose()


@pytest.fixture
def mock_request():
    return Mock()


def _import_payload() -> dict:
    return {
        "chain_id": "chain-a",
        "blocks": [
            {
                "chain_id": "chain-a",
                "height": 0,
                "hash": _hex("import-loop-block-0"),
                "parent_hash": "0x00",
                "proposer": "node-a",
                "timestamp": "2026-01-02T00:00:00",
                "tx_count": 0,
            }
        ],
        "accounts": [],
        "transactions": [],
    }


def _thread_spy(monkeypatch):
    """Wrap ``_import_chain_data`` to record the thread it runs on."""
    idents: list[int] = []
    original = rpc_sync._import_chain_data

    def spy(import_data):
        idents.append(threading.get_ident())
        return original(import_data)

    monkeypatch.setattr(rpc_sync, "_import_chain_data", spy)
    return idents


@pytest.mark.asyncio
async def test_import_chain_runs_import_off_the_event_loop(isolated_engine, mock_request, admin_signer, monkeypatch):
    loop_ident = threading.get_ident()
    idents = _thread_spy(monkeypatch)

    result = await rpc_sync.import_chain(mock_request, admin_signer(_import_payload()))

    assert result["success"] is True
    assert idents and idents[0] != loop_ident


@pytest.mark.asyncio
async def test_force_sync_document_fallback_runs_import_off_the_event_loop(
    isolated_engine, mock_request, admin_signer, monkeypatch
):
    loop_ident = threading.get_ident()
    idents = _thread_spy(monkeypatch)

    # No NDJSON support on the peer -> document fallback path.
    monkeypatch.setattr(rpc_sync, "_fetch_peer_chain_export_ndjson", AsyncMock(return_value=None))
    monkeypatch.setattr(
        rpc_sync,
        "_fetch_peer_chain_export",
        AsyncMock(return_value={"export_data": _import_payload()}),
    )
    monkeypatch.setattr(rpc_sync, "_validate_force_sync_peer_url", AsyncMock(return_value=None))

    result = await rpc_sync.force_sync(mock_request, admin_signer({"peer_url": "http://peer.example/export-chain"}))

    assert result["success"] is True
    assert idents and idents[0] != loop_ident
