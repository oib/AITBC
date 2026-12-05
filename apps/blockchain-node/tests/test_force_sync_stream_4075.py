"""AUDIT-BN-FORCE-SYNC-STREAM-1 (#4075): force_sync prefers a bounded-memory
NDJSON export/import, logs the peer's refusal reason, and set-sync-source
restarts only installed units (CLI half pinned separately)."""

import hashlib
import json
import secrets
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest
from aitbc_chain.config import settings
from aitbc_chain.models import Block
from aitbc_chain.rpc import sync as rpc_sync
from aitbc_chain.rpc import utils as rpc_utils
from eth_account import Account as EthAccount
from eth_keys import keys
from eth_utils import keccak
from sqlmodel import Session, create_engine, select

from aitbc_chain.metadata import chain_metadata


def _hex(value: str) -> str:
    return "0x" + hashlib.sha256(value.encode()).hexdigest()


@pytest.fixture(autouse=True)
def _isolated_nonce_store(tmp_path, monkeypatch):
    db_path = tmp_path / "admin_nonces_4075.db"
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
    db_path = tmp_path / "test_force_sync_stream_4075.db"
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


def _seed_chain(engine, chain_id: str, heights: range) -> None:
    with Session(engine) as session:
        for height in heights:
            session.add(
                Block(
                    chain_id=chain_id,
                    height=height,
                    hash=_hex(f"{chain_id}-block-{height}"),
                    parent_hash=_hex(f"{chain_id}-block-{height - 1}") if height else "0x00",
                    proposer="node-a",
                    timestamp=datetime(2026, 1, 1, 0, 0, height),
                    tx_count=0,
                )
            )
        session.commit()


def _block_row(height: int, chain_id: str) -> dict:
    return {
        "chain_id": chain_id,
        "height": height,
        "hash": _hex(f"{chain_id}-import-{height}"),
        "parent_hash": _hex(f"{chain_id}-import-{height - 1}") if height else "0x00",
        "proposer": "peer-node",
        "timestamp": "2026-01-01T00:00:00",
        "tx_count": 0,
    }


def _write_spool(spool: Path, chain_id: str, rows: list[dict]) -> Path:
    """Materialize the same on-disk shape _fetch_peer_chain_export_ndjson produces."""
    spool.mkdir(parents=True, exist_ok=True)
    (spool / "header.json").write_text(json.dumps({"type": "header", "chain_id": chain_id, "block_count": len(rows)}))
    sections = {
        "blocks": rows,
        "accounts": [],
        "transactions": [],
        "chain_parameters": [],
        "parameter_history": [],
    }
    for section, section_rows in sections.items():
        with (spool / f"{section}.jsonl").open("w") as fh:
            for row in section_rows:
                fh.write(json.dumps(row) + "\n")
    return spool


@pytest.mark.asyncio
async def test_export_chain_ndjson_streams_header_rows_footer(isolated_engine, mock_request):
    """The NDJSON variant emits the same rows as the document export, one
    JSON object per line, bracketed by header and footer (#4075)."""
    _seed_chain(isolated_engine, "chain-a", range(2))
    _seed_chain(isolated_engine, "chain-b", range(1))

    response = rpc_sync.export_chain_ndjson(mock_request, "chain-a")
    lines = []
    async for chunk in response.body_iterator:
        lines.extend(chunk.decode("utf-8").splitlines())
    messages = [json.loads(line) for line in lines if line.strip()]

    assert messages[0]["type"] == "header"
    assert messages[0]["chain_id"] == "chain-a"
    assert messages[0]["block_count"] == 2
    row_types = [m["type"] for m in messages[1:-1]]
    assert row_types == ["blocks", "blocks"]
    assert all(m["row"]["chain_id"] == "chain-a" for m in messages[1:-1])
    assert messages[-1]["type"] == "footer"
    assert messages[-1]["export_size_bytes"] > 0


@pytest.mark.asyncio
async def test_fetch_peer_chain_export_ndjson_spools_sections(monkeypatch):
    """The peer's NDJSON stream lands as per-section .jsonl spool files so the
    importer never holds the chain as one parsed object graph."""
    import requests

    lines = [
        {"type": "header", "chain_id": "chain-x", "block_count": 1},
        {"type": "blocks", "row": _block_row(0, "chain-x")},
        {"type": "accounts", "row": {"chain_id": "chain-x", "address": "alice", "balance": 5, "nonce": 0}},
        {"type": "footer", "export_size_bytes": 123},
    ]
    response = Mock(status_code=200)
    response.iter_lines = lambda: iter([json.dumps(m).encode() for m in lines])
    monkeypatch.setattr(requests, "get", Mock(return_value=response))

    spool = await rpc_sync._fetch_peer_chain_export_ndjson("http://192.0.2.10:8006")
    try:
        assert spool is not None
        header = json.loads((spool / "header.json").read_text())
        assert header["chain_id"] == "chain-x"
        block_rows = [json.loads(line) for line in (spool / "blocks.jsonl").read_text().splitlines()]
        assert block_rows == [_block_row(0, "chain-x")]
        account_rows = [json.loads(line) for line in (spool / "accounts.jsonl").read_text().splitlines()]
        assert account_rows[0]["address"] == "alice"
        assert (spool / "transactions.jsonl").exists()
    finally:
        import shutil

        shutil.rmtree(spool, ignore_errors=True)


@pytest.mark.asyncio
async def test_fetch_peer_chain_export_ndjson_404_returns_none(monkeypatch):
    """A peer without the stream endpoint falls back to the document export."""
    import requests

    response = Mock(status_code=404)
    monkeypatch.setattr(requests, "get", Mock(return_value=response))
    assert await rpc_sync._fetch_peer_chain_export_ndjson("http://192.0.2.10:8006") is None


@pytest.mark.asyncio
@pytest.mark.parametrize("fetch", ["_fetch_peer_chain_export", "_fetch_peer_chain_export_ndjson"])
async def test_peer_fetch_failure_logs_peer_and_status(monkeypatch, fetch):
    """Defect 1: the peer's HTTP refusal (status + body) must reach the node
    log — the client only ever saw a bare 'Failed to fetch peer chain: 400'."""
    import requests

    response = Mock(status_code=401)
    response.text = "admin signature required: unknown signer"
    monkeypatch.setattr(requests, "get", Mock(return_value=response))
    logger = Mock()
    monkeypatch.setattr(rpc_sync, "_logger", logger)

    fn = getattr(rpc_sync, fetch)
    with pytest.raises(Exception) as exc_info:
        await fn("http://192.0.2.10:8006")
    assert getattr(exc_info.value, "status_code", None) == 400
    warning_args = " ".join(str(a) for call in logger.warning.call_args_list for a in call.args)
    assert "192.0.2.10" in warning_args
    assert "401" in warning_args


def test_import_streamed_chain_roundtrip(isolated_engine, tmp_path):
    """A spooled export imports through the same validate-wipe-insert path as
    the document import, with file iterators instead of parsed lists."""
    spool = _write_spool(tmp_path / "spool", "chain-x", [_block_row(0, "chain-x"), _block_row(1, "chain-x")])
    result = rpc_sync._import_streamed_chain(spool)
    assert result["success"] is True
    assert result["imported_blocks"] == 2
    assert result["chain_id"] == "chain-x"
    with Session(isolated_engine) as session:
        heights = [b.height for b in session.exec(select(Block).where(Block.chain_id == "chain-x")).all()]
    assert heights == [0, 1]


def test_import_streamed_chain_rejects_empty(isolated_engine, tmp_path):
    from fastapi import HTTPException

    spool = _write_spool(tmp_path / "spool-empty", "chain-y", [])
    with pytest.raises(HTTPException) as exc_info:
        rpc_sync._import_streamed_chain(spool)
    assert exc_info.value.status_code == 400


@pytest.mark.asyncio
async def test_force_sync_prefers_stream_and_never_fetches_document(
    isolated_engine, mock_request, admin_signer, monkeypatch, tmp_path
):
    """force_sync takes the NDJSON path when the peer serves it — the legacy
    document fetch is not even attempted (#4075 defect 2)."""
    spool = _write_spool(tmp_path / "peer-spool", "chain-x", [_block_row(0, "chain-x")])

    async def _no_validate(peer_url):
        return None

    document_fetch = AsyncMock(side_effect=AssertionError("document export must not be fetched"))
    monkeypatch.setattr(rpc_sync, "_validate_force_sync_peer_url", _no_validate)
    monkeypatch.setattr(rpc_sync, "_fetch_peer_chain_export_ndjson", AsyncMock(return_value=spool))
    monkeypatch.setattr(rpc_sync, "_fetch_peer_chain_export", document_fetch)
    monkeypatch.setattr(rpc_sync, "import_advisory_acquire", lambda cid: None)
    monkeypatch.setattr(rpc_sync, "import_advisory_release", lambda held: None)

    signed = admin_signer({"peer_url": "http://192.0.2.10:8006"})
    result = await rpc_sync.force_sync(mock_request, signed)

    assert result["success"] is True
    assert result["synced_blocks"] == 1
    document_fetch.assert_not_awaited()
    with Session(isolated_engine) as session:
        blocks = session.exec(select(Block).where(Block.chain_id == "chain-x")).all()
    assert [b.height for b in blocks] == [0]


@pytest.mark.asyncio
async def test_force_sync_streamed_target_height_guard(isolated_engine, mock_request, admin_signer, monkeypatch, tmp_path):
    """target_height is checked against the stream header before the wipe."""
    from fastapi import HTTPException

    spool = _write_spool(tmp_path / "peer-spool-2", "chain-x", [_block_row(0, "chain-x")])

    async def _no_validate(peer_url):
        return None

    monkeypatch.setattr(rpc_sync, "_validate_force_sync_peer_url", _no_validate)
    monkeypatch.setattr(rpc_sync, "_fetch_peer_chain_export_ndjson", AsyncMock(return_value=spool))
    monkeypatch.setattr(rpc_sync, "import_advisory_acquire", lambda cid: None)
    monkeypatch.setattr(rpc_sync, "import_advisory_release", lambda held: None)

    signed = admin_signer({"peer_url": "http://192.0.2.10:8006", "target_height": 5})
    with pytest.raises(HTTPException) as exc_info:
        await rpc_sync.force_sync(mock_request, signed)
    assert exc_info.value.status_code == 400
    assert "cannot sync to height 5" in exc_info.value.detail
