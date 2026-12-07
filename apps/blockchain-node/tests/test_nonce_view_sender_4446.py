"""#4446 pins: ``nonce_view`` honours ``sender=`` — completeness is judged
over the sender's pending set, not the whole mempool's.

AUDIT-MEMPOOL-GLOBAL-WINDOW-REFUSES-PER-SENDER-OPS-1: since #4427/#4432 the
opt-in nonce view answers "incomplete" whenever the GLOBAL window
truncates. With ``sender=`` the node now filters before the limit+1
lookahead, so a chain-wide backlog above the page cap can no longer make
every per-sender nonce read incomplete (which 503'd every wallet /send).
"""

from __future__ import annotations

from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from aitbc_chain.rpc import transactions as txmod

CHAIN = "test-chain"
SENDER = "0x" + "aa" * 20
OTHER = "0x" + "bb" * 20


def _entry(sender: str, nonce: int, tx_hash: str) -> SimpleNamespace:
    return SimpleNamespace(tx_hash=tx_hash, content={"from": sender, "nonce": nonce, "payload": {}})


class _StubMempool:
    """Records which listing path the route took; serves a global backlog
    of foreign entries plus a small sender-scoped set."""

    def __init__(self, *, scoped_entries=None, global_entries=None, has_scoped=True):
        self.scoped_calls: list[dict] = []
        self.global_calls = 0
        self._scoped = scoped_entries if scoped_entries is not None else []
        self._global = global_entries if global_entries is not None else []
        self._has_scoped = has_scoped

    def list_transactions(self, chain_id=None, *, limit=None):
        self.global_calls += 1
        return self._global[:limit]


def _make_stub(*, scoped=None, globall=None, has_scoped=True):
    stub = _StubMempool(scoped_entries=scoped, global_entries=globall, has_scoped=has_scoped)
    if has_scoped:

        def get_pending_entries(chain_id=None, limit=100, *, sender=None):
            stub.scoped_calls.append({"chain_id": chain_id, "limit": limit, "sender": sender})
            return stub._scoped[:limit]

        stub.get_pending_entries = get_pending_entries
    return stub


@contextmanager
def _fake_scope(*_a, **_k):
    class _Result:
        def all(self):
            return []

    class _Session:
        def exec(self, _stmt):
            return _Result()

    yield _Session()


def _call(mempool, **kwargs):
    """Invoke the real route function against the stub mempool."""
    import aitbc_chain.mempool as mm

    orig = mm.get_mempool
    mm.get_mempool = lambda: mempool
    try:
        return txmod.get_mempool(MagicMock(), chain_id=CHAIN, **kwargs)
    finally:
        mm.get_mempool = orig


@pytest.fixture(autouse=True)
def _patch_scope(monkeypatch):
    monkeypatch.setattr(txmod, "session_scope", _fake_scope)


def test_nonce_view_sender_scopes_before_lookahead():
    """Global backlog of 501 foreign entries + 2 sender entries: the scoped
    view is COMPLETE — the backlog can no longer poison the per-sender read."""
    foreign = [_entry(OTHER, i, f"0xg{i:064x}") for i in range(501)]
    mine = [_entry(SENDER, 7, "0x" + "1" * 64), _entry(SENDER, 8, "0x" + "2" * 64)]
    stub = _make_stub(scoped=mine, globall=foreign)

    view = _call(stub, limit=500, nonce_view=True, sender=SENDER.upper())

    assert view["success"] is True
    assert view["nonce_view_complete"] is True
    assert view["count"] == 2
    # The scoped listing ran with the sender filter and limit+1 lookahead;
    # the global listing was never touched.
    assert stub.scoped_calls == [{"chain_id": CHAIN, "limit": 501, "sender": SENDER}]
    assert stub.global_calls == 0


def test_nonce_view_sender_full_sender_window_is_incomplete():
    """A sender with >limit pending entries still cannot be classified —
    the guard now measures the right population."""
    mine = [_entry(SENDER, i, f"0x{i:064x}") for i in range(501)]
    stub = _make_stub(scoped=mine)

    view = _call(stub, limit=500, nonce_view=True, sender=SENDER)

    assert view["success"] is False
    assert view["nonce_view_complete"] is False
    assert view["transactions"] == []


def test_nonce_view_sender_without_scoped_backend_is_incomplete():
    """A mempool double lacking get_pending_entries cannot prove the
    sender-scoped window — 'cannot classify', never a partial view."""
    stub = _make_stub(has_scoped=False)

    view = _call(stub, limit=500, nonce_view=True, sender=SENDER)

    assert view["success"] is False
    assert view["nonce_view_complete"] is False


def test_nonce_view_unscoped_still_uses_global_window():
    """No sender → the old global contract is unchanged: 501 global entries
    with limit=500 is incomplete."""
    foreign = [_entry(OTHER, i, f"0xg{i:064x}") for i in range(501)]
    stub = _make_stub(globall=foreign)

    view = _call(stub, limit=500, nonce_view=True)

    assert view["nonce_view_complete"] is False
    assert stub.global_calls == 1
    assert stub.scoped_calls == []
