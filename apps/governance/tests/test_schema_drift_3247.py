"""#3247 — /ready must detect alembic drift, not just DB connectivity.

``init_db`` never migrates (``create_all`` does not add columns; Postgres
skips schema work entirely), so a fast-forward deploy left
``alembic_version`` behind and every query touching a migrated column
500'd while ``/health`` and ``/ready`` stayed green — votes.voter_address
missing on node0/node1/node2. ``schema_drift`` compares the recorded
revisions with the script head; ``/ready`` now 503s on drift and startup
logs it at ERROR.
"""

from __future__ import annotations

import sqlite3

import pytest
from fastapi.testclient import TestClient

from aitbc.constants import DATA_DIR
from governance_service import storage
from governance_service.main import app

DB = DATA_DIR / "data" / "governance_service.db"


@pytest.fixture(autouse=True)
def _no_alembic_version():
    """The suite's sqlite DB is create_all-built: no alembic_version table.
    Ensure each test starts and ends in that state."""
    yield
    if DB.exists():
        con = sqlite3.connect(DB)
        try:
            con.execute("DROP TABLE IF EXISTS alembic_version")
            con.commit()
        finally:
            con.close()


def _set_alembic_version(rev: str) -> None:
    con = sqlite3.connect(DB)
    try:
        con.execute("CREATE TABLE IF NOT EXISTS alembic_version (version_num VARCHAR(32) NOT NULL)")
        con.execute("DELETE FROM alembic_version")
        con.execute("INSERT INTO alembic_version (version_num) VALUES (?)", (rev,))
        con.commit()
    finally:
        con.close()


@pytest.mark.asyncio
async def test_head_resolves_to_007():
    assert storage._alembic_head_revision() == "007"


@pytest.mark.asyncio
async def test_no_version_table_on_sqlite_is_not_drift():
    """create_all built the current-model schema — head-equivalent."""
    assert await storage.schema_drift() is None


@pytest.mark.asyncio
async def test_version_behind_head_is_drift():
    _set_alembic_version("006")
    drift = await storage.schema_drift()
    assert drift is not None
    assert "006" in drift and "007" in drift


@pytest.mark.asyncio
async def test_version_at_head_is_not_drift():
    _set_alembic_version("007")
    assert await storage.schema_drift() is None


def test_ready_503s_on_drift():
    _set_alembic_version("006")
    r = TestClient(app).get("/ready")
    assert r.status_code == 503
    assert r.json()["status"] == "not_ready"


def test_ready_200_without_version_table():
    r = TestClient(app).get("/ready")
    assert r.status_code == 200
    assert r.json()["status"] == "ready"
