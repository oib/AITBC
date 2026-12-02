"""#3869 pin: the governance async engine installs WAL/busy_timeout pragmas
on every pooled sqlite connection (same pattern as market storage #1761 and
coordinator-api #1560)."""

from __future__ import annotations

import pytest

from governance_service import storage


@pytest.mark.asyncio
async def test_engine_installs_sqlite_pragmas():
    if storage.engine.dialect.name != "sqlite":
        pytest.skip("sqlite-only pragma pin")
    async with storage.engine.connect() as conn:
        busy = (await conn.exec_driver_sql("PRAGMA busy_timeout")).scalar()
        sync = (await conn.exec_driver_sql("PRAGMA synchronous")).scalar()
        mode = (await conn.exec_driver_sql("PRAGMA journal_mode")).scalar()
    assert busy == 30000
    assert sync == 1  # NORMAL
    assert str(mode).lower() == "wal"
