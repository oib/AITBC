"""MEM-SYNC-CATCHUP-1 (#3873): bound sync catch-up memory.

Pins the three remediations:

- ``_calculate_dynamic_batch_size`` caps initial/large-gap batches at the
  (lowered) configured maxima instead of materializing up-to-1000-block
  ``/rpc/blocks-range`` responses during IBD.
- ``_fetch_accounts_by_address`` hydrates only the Account rows a state
  payload names (chunked IN lookups), not the whole chain's account table.
- ``compute_state_root_full_rows`` produces the identical state root as
  ``compute_state_root_full`` without constructing per-account ORM objects.
"""

from __future__ import annotations

from contextlib import contextmanager

import pytest
from aitbc_chain.base_models import Account
from aitbc_chain.config import settings
from aitbc_chain.metadata import chain_metadata
from aitbc_chain.state.state_root_utils import compute_state_root_full, compute_state_root_full_rows
from aitbc_chain.sync import ChainSync
from aitbc_chain.sync_state import _fetch_accounts_by_address
from sqlmodel import Session, create_engine

CHAIN = "sync-catchup-memory"

ADDR_A = "0x" + "11" * 20
ADDR_B = "0x" + "22" * 20
ADDR_C = "0x" + "33" * 20
ADDR_OTHER_CHAIN = "0x" + "44" * 20


@pytest.fixture()
def session_factory(tmp_path, monkeypatch):
    monkeypatch.setenv("AITBC_DATA_DIR", str(tmp_path))
    engine = create_engine(f"sqlite:///{tmp_path}/chain.db")
    chain_metadata.create_all(engine)

    @contextmanager
    def factory():
        with Session(engine) as session:
            yield session
            session.commit()

    return factory


def _seed_accounts(session_factory) -> None:
    with session_factory() as session:
        session.add(Account(chain_id=CHAIN, address=ADDR_A, balance=1000, nonce=3))
        session.add(Account(chain_id=CHAIN, address=ADDR_B, balance=500, nonce=1))
        session.add(Account(chain_id=CHAIN, address=ADDR_C, balance=7, nonce=0))
        session.add(Account(chain_id="other-chain", address=ADDR_OTHER_CHAIN, balance=1, nonce=0))
        session.commit()


def _make_sync(session_factory) -> ChainSync:
    return ChainSync(session_factory, chain_id=CHAIN, validate_signatures=False)


# --- (a) bulk batch bounds -------------------------------------------------


def test_dynamic_batch_size_initial_gap_capped(session_factory, monkeypatch):
    monkeypatch.setattr(settings, "initial_sync_max_batch_size", 100)
    sync = _make_sync(session_factory)
    # gap > initial_sync_threshold (10000) -> the initial-sync cap, not 1000.
    assert sync._calculate_dynamic_batch_size(50_000) == 100


def test_dynamic_batch_size_respects_env_override(session_factory, monkeypatch):
    monkeypatch.setattr(settings, "initial_sync_max_batch_size", 42)
    monkeypatch.setattr(settings, "large_gap_max_batch_size", 77)
    sync = _make_sync(session_factory)
    assert sync._calculate_dynamic_batch_size(50_000) == 42
    # large-gap band (1000 < gap <= 10000) -> large_gap_max_batch_size.
    assert sync._calculate_dynamic_batch_size(5_000) <= 77


def test_response_cap_default_is_bounded():
    # The wire-size safety cap must stay in the tens-of-MiB range (#3873);
    # the old 512 MiB default allowed ~1.5-2.5 GiB of parsed JSON per batch.
    assert settings.sync_blocks_range_response_max_bytes <= 128 * 1024 * 1024


# --- (b) state apply materialization ---------------------------------------


def test_fetch_accounts_by_address_returns_only_named_rows(session_factory):
    _seed_accounts(session_factory)
    with session_factory() as session:
        account_map = _fetch_accounts_by_address(session, CHAIN, [ADDR_A, ADDR_C])
        assert set(account_map) == {ADDR_A, ADDR_C}
        assert account_map[ADDR_A].balance == 1000
        assert account_map[ADDR_C].balance == 7


def test_fetch_accounts_by_address_chunks_large_lists(session_factory, monkeypatch):
    _seed_accounts(session_factory)
    monkeypatch.setattr("aitbc_chain.sync_state._ACCOUNT_LOOKUP_CHUNK_SIZE", 1)
    with session_factory() as session:
        account_map = _fetch_accounts_by_address(session, CHAIN, [ADDR_A, ADDR_B, ADDR_C])
        assert set(account_map) == {ADDR_A, ADDR_B, ADDR_C}


def test_fetch_accounts_by_address_ignores_other_chains(session_factory):
    _seed_accounts(session_factory)
    with session_factory() as session:
        # Same address spelling on another chain must not leak in.
        account_map = _fetch_accounts_by_address(session, CHAIN, [ADDR_OTHER_CHAIN])
        assert account_map == {}
        other = _fetch_accounts_by_address(session, "other-chain", [ADDR_OTHER_CHAIN])
        assert set(other) == {ADDR_OTHER_CHAIN}


def test_state_root_full_rows_matches_full(session_factory):
    _seed_accounts(session_factory)
    with session_factory() as session:
        expected = compute_state_root_full(session, CHAIN)
        actual = compute_state_root_full_rows(session, CHAIN)
        assert actual == expected
        assert actual is not None and actual.startswith("0x")


def test_state_root_rows_empty_chain(session_factory):
    with session_factory() as session:
        # No accounts -> deterministic empty-trie root, same as full path.
        assert compute_state_root_full_rows(session, CHAIN) == compute_state_root_full(session, CHAIN)
