"""#4202: export sections must come from one snapshot.

``export-chain``/``export-chain-stream`` read blocks, accounts and
transactions as separate autocommit SELECTs — pysqlite never holds a
read transaction for SELECT-only work — so on a live peer each section
saw a different committed height and ``force_sync`` imported the mix as
one chain. The fix issues an explicit ``BEGIN`` on the session's
connection, pinning one WAL read snapshot for the whole stream.

Pin: seed one block + one account, stream the NDJSON export, and commit
a new block + balance change on a second connection *between* the blocks
and accounts sections. Post-fix the accounts row still shows the old
balance; pre-fix it shows the new one.
"""

from __future__ import annotations

import json
from contextlib import contextmanager
from datetime import UTC, datetime

import pytest
from sqlmodel import Session, create_engine, select

from aitbc_chain.metadata import chain_metadata
from aitbc_chain.models import Account, Block
from aitbc_chain.rpc import sync as rpc_sync


@pytest.fixture
def isolated_engine(tmp_path, monkeypatch):
    db_path = tmp_path / "test_export_snapshot.db"
    engine = create_engine(f"sqlite:///{db_path}", echo=False)
    chain_metadata.create_all(engine)
    # Production engines set WAL on connect; the mid-stream writer needs it
    # so its commit does not queue behind the export's read snapshot.
    with engine.begin() as conn:
        conn.exec_driver_sql("PRAGMA journal_mode=WAL")

    @contextmanager
    def _session_scope(*args, **kwargs):
        with Session(engine) as session:
            yield session

    monkeypatch.setattr(rpc_sync, "session_scope", _session_scope)
    try:
        yield engine, db_path
    finally:
        engine.dispose()


def _seed(engine) -> None:
    with Session(engine) as session:
        session.add(
            Block(
                chain_id="chain-a",
                height=0,
                hash="0x" + "aa" * 32,
                parent_hash="0x00",
                proposer="node-a",
                timestamp=datetime(2026, 1, 1, tzinfo=UTC),
                tx_count=0,
            )
        )
        session.add(Account(chain_id="chain-a", address="alice", balance=100, nonce=0))
        session.commit()


def _commit_mid_stream(engine) -> None:
    """A live writer commits a block and a balance change mid-export."""
    with Session(engine) as session:
        session.add(
            Block(
                chain_id="chain-a",
                height=1,
                hash="0x" + "bb" * 32,
                parent_hash="0x" + "aa" * 32,
                proposer="node-a",
                timestamp=datetime(2026, 1, 1, 0, 0, 1, tzinfo=UTC),
                tx_count=0,
            )
        )
        account = session.exec(select(Account).where(Account.chain_id == "chain-a", Account.address == "alice")).one()
        account.balance = 999
        session.add(account)
        session.commit()


def _account_balance(row: dict) -> int:
    for key in ("balance", "account_balance"):
        if key in row:
            return int(row[key])
    raise AssertionError(f"account row has no balance field: {sorted(row)}")


@pytest.mark.asyncio
async def test_ndjson_sections_share_one_snapshot(isolated_engine):
    engine, _db_path = isolated_engine
    _seed(engine)

    gen = rpc_sync._stream_chain_export_ndjson("chain-a")
    header = None
    block_rows = []
    account_rows = []

    # Pull header + exactly block_count block rows, then pause BEFORE the
    # accounts SELECT runs — the external commit lands between sections.
    for raw in gen:
        line = json.loads(raw)
        if line["type"] == "header":
            header = line
            continue
        if line["type"] == "blocks":
            block_rows.append(line["row"])
            if len(block_rows) >= int(header["block_count"]):
                break
    assert header is not None and len(block_rows) == 1

    _commit_mid_stream(engine)

    for raw in gen:
        line = json.loads(raw)
        if line["type"] == "accounts":
            account_rows.append(line["row"])

    assert account_rows, "no account rows in export"
    # The whole stream is one snapshot: the mid-stream commit is invisible.
    assert all(_account_balance(r) == 100 for r in account_rows)
    assert all(r.get("chain_id") == "chain-a" for r in account_rows)
