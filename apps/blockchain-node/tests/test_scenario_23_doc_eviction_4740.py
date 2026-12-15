"""Pin for docs/scenarios/23_mempool_eviction_order.md step 3 (#4740).

The doc's validation snippet fills a max_size=5 pool, evicts the
lowest-bid entry, then expects an equal-fee bid to be refused. The
original snippet never re-filled the slot the eviction freed, so the
second ``_evict_for_capacity`` call hit the ``len < max_size`` early
return and the ``else: raise AssertionError`` fired instead of the
expected ValueError. This test runs the corrected snippet verbatim.
"""

from __future__ import annotations

from aitbc_chain.mempool import InMemoryMempool, PendingTransaction


def test_scenario_23_doc_eviction_snippet() -> None:
    mp = InMemoryMempool(max_size=5, chain_id="test")
    chain_txs = mp._get_chain_transactions("test")
    for name, ts in [("tx_oldest", 100.0), ("tx_middle", 200.0), ("tx_newest", 300.0)]:
        chain_txs[name] = PendingTransaction(tx_hash=name, fee=1, received_at=ts, content={"hash": name})
    for name in ["tx_fill1", "tx_fill2"]:
        chain_txs[name] = PendingTransaction(tx_hash=name, fee=100, received_at=400.0, content={"hash": name})
    # Pool is now at max_size=5. _evict_for_capacity only makes room for a
    # strictly better bid: fee 2 evicts the lowest pending (tx_oldest, fee 1);
    # an equal-fee bid raises ValueError instead of evicting.
    mp._evict_for_capacity("test", chain_txs, 2)
    remaining = set(chain_txs.keys())
    assert "tx_oldest" not in remaining
    assert "tx_newest" in remaining
    # _evict_for_capacity only evicts — the caller inserts the winning bid
    # afterwards (mempool.py add path). Refill the freed slot so the pool is
    # full again, otherwise the next call returns early and never raises.
    chain_txs["tx_bid2"] = PendingTransaction(tx_hash="tx_bid2", fee=2, received_at=500.0, content={"hash": "tx_bid2"})
    try:
        mp._evict_for_capacity("test", chain_txs, 1)
    except ValueError as e:
        assert "does not beat lowest pending fee" in str(e)
    else:
        raise AssertionError("equal-fee bid must be refused on a full pool")
