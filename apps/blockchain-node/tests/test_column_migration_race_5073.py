"""#5073 pins — node and rpc started together race on adding a new column.

Both services run ``init_db`` at startup against the same chain.db. The
column migration inspects each table, then ALTERs whatever is missing —
and between the inspection and the ALTER there is no serialization. When
node and rpc start together (parallel systemd units), both inspect the
pre-migration schema, both decide the column is missing, and both ALTER.
The loser hits ``duplicate column name`` and crashes on start.

Desired behaviour (pinned here): the loser of the race survives — a
duplicate-column error on a column that now exists is proof the other
process won, not a schema fault, and startup continues.

The race is reproduced deterministically: the competitor's winning ALTER
is applied to the database for real, while the migration's inspector is
patched to report the stale pre-race column set — exactly what the loser
read before the winner committed. Pre-fix the migration crashes; post-fix
it verifies the column landed and moves on.
"""

import sqlite3

import pytest
from sqlalchemy import create_engine, text

import aitbc_chain.database as dbm
from aitbc_chain.database import _migrate_existing_columns, chain_metadata

TABLE = "agent_identity"
COLUMN = "display_name"


def _cols(db_path, table):
    con = sqlite3.connect(db_path)
    try:
        return {r[1] for r in con.execute(f"PRAGMA table_info({table})")}
    finally:
        con.close()


@pytest.fixture
def old_db(tmp_path):
    """A chain db whose schema predates the COLUMN column."""
    path = tmp_path / "chain.db"
    engine = create_engine(f"sqlite:///{path}")
    chain_metadata.create_all(engine)
    with engine.begin() as conn:
        conn.execute(text(f"ALTER TABLE {TABLE} DROP COLUMN {COLUMN}"))
    engine.dispose()
    assert COLUMN not in _cols(str(path), TABLE)
    return str(path)


class _StaleInspector:
    """Inspector proxy reporting the pre-race column set — what the race
    loser read before the winner's ALTER committed."""

    def __init__(self, real, table, hidden_column):
        self._real = real
        self._table = table
        self._hidden = hidden_column

    def has_table(self, name):
        return self._real.has_table(name)

    def get_columns(self, name):
        cols = self._real.get_columns(name)
        if name == self._table:
            return [c for c in cols if c["name"] != self._hidden]
        return cols


def _run_with_stale_inspector(db_path, monkeypatch):
    engine = create_engine(f"sqlite:///{db_path}")
    real_inspect = dbm.inspect

    def stale_inspect(eng):
        return _StaleInspector(real_inspect(eng), TABLE, COLUMN)

    monkeypatch.setattr(dbm, "inspect", stale_inspect)
    try:
        _migrate_existing_columns(engine)
    finally:
        engine.dispose()


def test_migration_adds_missing_column_normally(old_db):
    """Control: unraced migration of a genuinely-old db still works."""
    engine = create_engine(f"sqlite:///{old_db}")
    try:
        _migrate_existing_columns(engine)
    finally:
        engine.dispose()
    assert COLUMN in _cols(old_db, TABLE)


def test_race_loser_survives_duplicate_column(old_db, monkeypatch):
    """Attack pin: the competitor wins the ALTER race between the loser's
    inspection and its own ALTER. The loser must not crash on start."""
    # The competitor wins: the column is really there now...
    engine = create_engine(f"sqlite:///{old_db}")
    with engine.begin() as conn:
        conn.execute(text(f"ALTER TABLE {TABLE} ADD COLUMN {COLUMN} VARCHAR"))
    engine.dispose()
    assert COLUMN in _cols(old_db, TABLE)
    # ...but the loser's inspection happened before that — it still tries
    # the ALTER. Pre-fix this raises sqlite's duplicate-column OperationalError
    # out of init_db and the service crashes on start.
    _run_with_stale_inspector(old_db, monkeypatch)
    assert COLUMN in _cols(old_db, TABLE)


def test_schema_fault_still_fails_loudly(old_db, monkeypatch):
    """Control: tolerance for the race must not swallow real schema faults.
    A duplicate-column error for a column whose type/constraints do NOT
    match the model — here simulated by a competitor adding the column
    with the wrong type — is a corrupt schema, not a lost race, and startup
    must still fail rather than boot onto it."""
    engine = create_engine(f"sqlite:///{old_db}")
    with engine.begin() as conn:
        # competitor adds the column as BLOB — present, but wrong
        conn.execute(text(f"ALTER TABLE {TABLE} ADD COLUMN {COLUMN} BLOB"))
    engine.dispose()
    # any loud failure is fine here — the point is startup does not pass silently
    with pytest.raises(Exception):  # noqa: B017
        _run_with_stale_inspector(old_db, monkeypatch)
