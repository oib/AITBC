"""#3875 MEM-P2P-MEMPOOL-SERIAL-1: serialization dedup pins.

- p2p fan-out (broadcast, mempool sync, tx relay, ping) encodes each
  message once and reuses the bytes for every peer.
- p2p/gossip ingest hashes the body once and hands the hash to admission
  validation and ``mempool.add`` instead of serializing three times.
- ``/mempool`` returns each entry's stored ``tx_hash`` and never recomputes
  it on the read path.
- escrow funding-lock probes read the returned ``tx_hash`` instead of
  re-hashing every mempool body per call.
"""

from __future__ import annotations

from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlmodel import Session, create_engine
from starlette.requests import Request

import aitbc_chain.mempool as mempool_mod
import aitbc_chain.rpc.transactions as rpc_tx
from aitbc_chain.metadata import chain_metadata
from aitbc_chain.mempool import InMemoryMempool, compute_tx_hash
from aitbc_chain.mempool_common import compute_mempool_entry_hash, mempool_response_tx_hash
from aitbc_chain.p2p_network import P2PNetworkService

CHAIN = "test-chain"


@pytest.fixture(autouse=True)
def _no_rate_limit(monkeypatch):
    monkeypatch.setenv("AITBC_ENABLE_RATE_LIMITING", "false")


def _request() -> Request:
    return Request(
        {
            "type": "http",
            "method": "GET",
            "headers": {},
            "client": ("192.0.2.7", 1234),
            "query_string": b"",
            "path": "/",
            "server": ("test", 80),
        }
    )


def _service() -> P2PNetworkService:
    return P2PNetworkService(host="127.0.0.1", port=7070, node_id="self", chain_id=CHAIN)


def _writer() -> MagicMock:
    w = MagicMock()
    w.write = MagicMock()
    w.drain = AsyncMock()
    return w


def _tx() -> dict:
    return {
        "chain_id": CHAIN,
        "type": "TRANSFER",
        "from": "0x" + "11" * 20,
        "to": "0x" + "22" * 20,
        "amount": 5,
        "value": 5,
        "fee": 7,
        "nonce": 0,
        "payload": {},
        "signature": "0xsig",
    }


# --- p2p fan-out: encode once, reuse bytes ---------------------------------


@pytest.mark.asyncio
async def test_broadcast_to_peers_encodes_once(monkeypatch):
    svc = _service()
    writers = [_writer(), _writer(), _writer()]
    svc.active_connections = {"a": writers[0], "b": writers[1], "c": writers[2]}

    calls = []
    from aitbc_chain.network import compression as comp

    real_encode = comp.encode_payload

    def counting(message):
        calls.append(message)
        return real_encode(message)

    monkeypatch.setattr("aitbc_chain.network.compression.encode_payload", counting)

    await svc.broadcast_to_peers({"type": "status", "height": 3})

    assert len(calls) == 1
    payload = writers[0].write.call_args[0][0]
    for w in writers:
        w.write.assert_called_once_with(payload)
        w.drain.assert_awaited_once()


@pytest.mark.asyncio
async def test_relay_p2p_transaction_encodes_once_and_reuses_tx_hash(monkeypatch):
    """Ingest computes tx_hash once; the forward fan-out encodes once and
    every peer (except the source) gets identical bytes."""
    svc = _service()
    svc.seen_txs = set()
    src, p1, p2 = _writer(), _writer(), _writer()
    svc.active_connections = {"src": src, "p1": p1, "p2": p2}

    added = {}

    class _Pool:
        def add(self, tx, chain_id=None, tx_hash=None):
            added["tx"] = tx
            added["chain_id"] = chain_id
            added["tx_hash"] = tx_hash
            return tx_hash

    monkeypatch.setattr(mempool_mod, "get_mempool", lambda: _Pool())
    validated = {}

    def _validate(tx_data, mempool, *, tx_hash=None):
        validated["tx_hash"] = tx_hash

    monkeypatch.setattr("aitbc_chain.rpc.transactions._validate_transaction_admission", _validate)
    monkeypatch.setattr("aitbc_chain.p2p_network.compute_tx_hash", lambda tx: "0xRELAYHASH")

    encodes = []
    monkeypatch.setattr(
        "aitbc_chain.network.compression.encode_payload",
        lambda message: encodes.append(message) or "GZ:encoded",
    )

    await svc._relay_p2p_transaction(_tx(), src, "src")

    assert validated["tx_hash"] == "0xRELAYHASH"
    assert added["tx_hash"] == "0xRELAYHASH"
    assert added["chain_id"] == CHAIN
    # One encode for the whole fan-out; identical bytes to both peers.
    assert len(encodes) == 1
    assert encodes[0]["type"] == "new_transaction"
    payload = p1.write.call_args[0][0]
    p2.write.assert_called_once_with(payload)
    src.write.assert_not_called()


# --- /mempool: stored tx_hash on the wire, zero recomputes ------------------


def _empty_scope(engine):
    @contextmanager
    def scope(chain_id: str = ""):
        with Session(engine) as session:
            yield session

    return scope


def test_mempool_endpoint_returns_stored_tx_hash_without_rehashing(monkeypatch):
    pool = InMemoryMempool(chain_id=CHAIN)
    tx_a = _tx()
    tx_b = {**_tx(), "nonce": 1, "fee": 9}
    hash_a = pool.add(dict(tx_a), CHAIN)
    # Explicit-hash admission: stored hash deliberately differs from the
    # canonical recompute — the response must carry the stored one.
    hash_b = "0x" + "ab" * 32
    pool.add(dict(tx_b), CHAIN, tx_hash=hash_b)

    engine = create_engine("sqlite://", connect_args={"check_same_thread": False})
    chain_metadata.create_all(engine)
    monkeypatch.setattr(rpc_tx, "session_scope", _empty_scope(engine))
    monkeypatch.setattr(mempool_mod, "get_mempool", lambda: pool)

    calls = []
    real_hash = mempool_mod.compute_tx_hash

    def counting(tx):
        calls.append(tx)
        return real_hash(tx)

    # Patched after pool.add so admission hashing is not counted; the read
    # path must not hash at all now that entries carry stored hashes.
    monkeypatch.setattr(mempool_mod, "compute_tx_hash", counting)

    out = rpc_tx.get_mempool(_request(), chain_id=CHAIN, limit=100)

    assert out["success"] is True
    assert out["count"] == 2
    by_hash = {t["tx_hash"]: t for t in out["transactions"]}
    assert set(by_hash) == {hash_a, hash_b}
    assert all(t["state"] == "pending" for t in out["transactions"])
    assert calls == []


def test_drop_sealed_pending_hashes_raw_dicts_once(monkeypatch):
    """Legacy dict input (no stored hash): one canonical hash per tx feeds
    the sealed probe, the filter and the response field."""
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False})
    chain_metadata.create_all(engine)
    monkeypatch.setattr(rpc_tx, "session_scope", _empty_scope(engine))

    pending = [_tx(), {**_tx(), "nonce": 2}]
    calls = []
    real_hash = mempool_mod.compute_tx_hash

    def counting(tx):
        calls.append(tx)
        return real_hash(tx)

    monkeypatch.setattr(mempool_mod, "compute_tx_hash", counting)

    class _Pool:
        def reconcile_sealed(self, chain_id, hashes):
            return 0

    out = rpc_tx._drop_sealed_pending(CHAIN, _Pool(), pending)

    assert len(calls) == 2  # one per tx, not two
    assert {t["tx_hash"] for t in out} == {compute_tx_hash(pending[0]), compute_tx_hash(pending[1])}
    assert all(t["state"] == "pending" for t in out)


# --- escrow probes: read the returned tx_hash --------------------------------


def _mempool_resp(transactions: list, count: int | None = None) -> SimpleNamespace:
    return SimpleNamespace(
        status_code=200,
        json=lambda: {"success": True, "transactions": transactions, "count": len(transactions) if count is None else count},
    )


@pytest.mark.asyncio
async def test_pending_lock_tx_hashes_use_returned_tx_hash(monkeypatch):
    import aitbc_chain.rpc.escrow_routes as escrow_routes

    monkeypatch.setenv("CHAIN_ID", CHAIN)
    declared = "0x" + "cd" * 32
    # Bodies deliberately unhashable-looking: the declared field must win
    # and the canonical recompute must not run for these entries.
    entries = [{"tx_hash": declared, "type": "TRANSFER"}, {"type": "TRANSFER", "payload": {}}]
    monkeypatch.setattr(escrow_routes.SharedHttpClient, "get", AsyncMock(return_value=_mempool_resp(entries)))

    hashes = await escrow_routes._pending_lock_tx_hashes()

    assert hashes is not None
    assert declared in hashes
    assert compute_mempool_entry_hash(entries[1]) in hashes


@pytest.mark.asyncio
async def test_sweeper_pending_hashes_use_returned_tx_hash(monkeypatch):
    from aitbc_chain.rpc import escrow_settlement_sweeper_scan as ess

    monkeypatch.setenv("HUB_BLOCKCHAIN_RPC_URL", "http://proposer:8202/rpc")
    monkeypatch.setenv("CHAIN_ID", CHAIN)
    declared = "0x" + "ef" * 32
    entries = [{"tx_hash": declared, "type": "ESCROW_RELEASE"}]
    monkeypatch.setattr(ess.SharedHttpClient, "get", AsyncMock(return_value=_mempool_resp(entries)))

    hashes = await ess._proposer_pending_hashes()

    assert hashes == {declared}


def test_mempool_response_tx_hash_prefers_declared_then_recomputes():
    declared = "0x" + "12" * 32
    body = {"type": "TRANSFER", "payload": {}, "state": "pending"}
    assert mempool_response_tx_hash({**body, "tx_hash": declared}) == declared
    # No declared field: canonical recompute over the admitted body
    # (response-only keys stripped).
    assert mempool_response_tx_hash(body) == compute_mempool_entry_hash(body)
    assert mempool_response_tx_hash(body) == compute_tx_hash({"type": "TRANSFER", "payload": {}})
