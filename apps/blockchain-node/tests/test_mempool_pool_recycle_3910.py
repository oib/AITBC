"""#3910 pin: the psycopg2 mempool engine carries pool_recycle like every
other fleet engine — a connection held past the server's idle cutoff must
be recycled, not discovered dead mid-transaction."""

from __future__ import annotations

from aitbc_chain.mempool import DatabaseMempool


def test_mempool_engine_pool_recycle(tmp_path):
    mempool = DatabaseMempool(f"sqlite:///{tmp_path}/mempool.db")
    try:
        assert mempool._engine.pool._recycle == 3600
    finally:
        mempool._engine.dispose()
