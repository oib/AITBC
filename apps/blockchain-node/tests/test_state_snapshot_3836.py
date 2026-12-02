"""#3836 — /rpc/state/snapshot memory bounds.

The snapshot endpoint is inherently O(chain size) — its payload IS the
full account set and the state root is a pure-Python trie rebuild — but
the pre-fix code tripled the transient footprint: ORM ``Account``
entities pinned in the session identity map, an intermediate
``dict[str, Account]`` for the root, and unbounded aux serialization
(``serialize_aux_rows`` was called with no ``max_rows`` while the delta
path already passed ``settings.sync_aux_max_rows``).

These tests pin the bounded behavior:

- accounts are read as ``(address, balance, nonce)`` column tuples and
  the root comes from ``StateManager.compute_state_root_rows`` — the
  returned ``state_root`` must be bit-identical to the dict-based
  ``compute_state_root`` path and to ``compute_state_root_full``;
- aux serialization receives ``settings.sync_aux_max_rows`` — an
  over-cap aux table refuses the snapshot with 503 instead of shipping
  rows the follower's ingest bound would reject anyway (or, worse, a
  silently partial table).
"""

from __future__ import annotations

from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from fastapi import HTTPException
from sqlmodel import Session, create_engine

import aitbc_chain.rpc.accounts as rpc_accounts
from aitbc_chain.aux_state import serialize_aux_rows
from aitbc_chain.base_models import Account, Stake
from aitbc_chain.config import settings
from aitbc_chain.metadata import chain_metadata
from aitbc_chain.state.merkle_patricia_trie import StateManager
from aitbc_chain.state.state_root_utils import compute_state_root_full

CHAIN = "snapshot-3836"

ADDR_A = "0x" + "11" * 20
ADDR_B = "0x" + "22" * 20
ADDR_C = "0x" + "33" * 20


@pytest.fixture()
def engine(tmp_path, monkeypatch):
    monkeypatch.setenv("AITBC_DATA_DIR", str(tmp_path))
    eng = create_engine(f"sqlite:///{tmp_path}/chain.db")
    chain_metadata.create_all(eng)

    @contextmanager
    def scope(chain_id: str = "", **_kwargs: Any):
        with Session(eng) as session:
            yield session
            session.commit()

    monkeypatch.setattr(rpc_accounts, "session_scope", scope)
    return eng


def _seed(session: Session) -> None:
    session.add_all(
        [
            Account(chain_id=CHAIN, address=ADDR_A, balance=100, nonce=1),
            Account(chain_id=CHAIN, address=ADDR_B, balance=200, nonce=2),
            Account(chain_id=CHAIN, address=ADDR_C, balance=300, nonce=3),
        ]
    )
    session.add(
        Stake(
            chain_id=CHAIN,
            address=ADDR_A,
            amount=5,
            locked_until=datetime.now(UTC) + timedelta(days=1),
            status="active",
        )
    )
    session.commit()


def test_snapshot_state_root_matches_full_recompute(engine):
    with Session(engine) as s:
        _seed(s)

    result = rpc_accounts.get_state_snapshot(None, CHAIN)  # type: ignore[arg-type]

    assert result["chain_id"] == CHAIN
    assert result["account_count"] == 3
    # Deterministic order: the dump is sorted by address.
    assert [a["address"] for a in result["accounts"]] == sorted([ADDR_A, ADDR_B, ADDR_C])
    assert result["accounts"][0] == {"address": ADDR_A, "balance": 100, "nonce": 1}

    with Session(engine) as s:
        expected_root = compute_state_root_full(s, CHAIN)
    assert result["state_root"] == expected_root

    # Aux rows still ship on the snapshot path.
    assert len(result["aux_state"]["stakes"]) == 1


def test_compute_state_root_rows_equals_dict_path():
    accounts = {
        ADDR_A: Account(chain_id=CHAIN, address=ADDR_A, balance=100, nonce=1),
        ADDR_B: Account(chain_id=CHAIN, address=ADDR_B, balance=200, nonce=2),
        ADDR_C: Account(chain_id=CHAIN, address=ADDR_C, balance=300, nonce=3),
    }
    manager = StateManager()
    dict_root = manager.compute_state_root(accounts)
    rows_root = manager.compute_state_root_rows(
        [(ADDR_C, 300, 3), (ADDR_A, 100, 1), (ADDR_B, 200, 2)]  # unsorted on purpose
    )
    assert rows_root == dict_root
    # Deadline semantics match the dict path.
    expired_rows = [(ADDR_A, 100, 1), (ADDR_B, 200, 2), (ADDR_C, 300, 3)]
    with pytest.raises(TimeoutError):
        manager.compute_state_root_rows(expired_rows, deadline=0.0)


def test_snapshot_aux_over_cap_refuses(engine, monkeypatch):
    """An aux table beyond sync_aux_max_rows must not ship a partial dump."""
    with Session(engine) as s:
        _seed(s)

    monkeypatch.setattr(settings, "sync_aux_max_rows", 0)
    with pytest.raises(HTTPException) as excinfo:
        rpc_accounts.get_state_snapshot(None, CHAIN)  # type: ignore[arg-type]
    assert excinfo.value.status_code == 503

    # Same seed under the default cap still serves the snapshot.
    monkeypatch.setattr(settings, "sync_aux_max_rows", 5000)
    result = rpc_accounts.get_state_snapshot(None, CHAIN)  # type: ignore[arg-type]
    assert result["account_count"] == 3


def test_serialize_aux_rows_cap_semantics_unchanged(engine):
    """The serializer contract the endpoint now relies on: cap → truncated,
    overflowing table's rows are never materialized into the payload."""
    with Session(engine) as s:
        _seed(s)
        capped = serialize_aux_rows(s, CHAIN, max_rows=0)
        assert capped["truncated"] is True
        assert "stakes" not in capped["tables"]
        uncapped = serialize_aux_rows(s, CHAIN)
        assert len(uncapped["tables"]["stakes"]) == 1
