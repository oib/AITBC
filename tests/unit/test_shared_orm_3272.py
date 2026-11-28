"""#3272 — aitbc_shared.orm must not default to a CWD sqlite file or
create_all across the global SQLModel metadata.

``aitbc_shared.orm`` had no production consumers, which is exactly why
its two defects survived: ``get_engine``/``get_session``/``init_db``
defaulted to ``sqlite:///aitbc.db`` relative to the process CWD, and
``init_db`` ran ``SQLModel.metadata.create_all`` unscoped — creating
every table registered on the global metadata, including models
belonging to unrelated apps imported into the same process.

The helpers now require an explicit ``database_url`` and ``init_db``
scopes ``create_all`` to this package's own three tables. (The README
half of this row — the phantom ``MarketBid`` — was already fixed on
``verify-3276``.)

The worktree ``aitbc_shared`` package is loaded by path: the venv's
editable install points at the main checkout, which lags this branch
until merge.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest
from sqlmodel import Field, SQLModel

REPO_ROOT = Path(__file__).resolve().parents[2]
SHARED_PKG = REPO_ROOT / "packages/aitbc-shared/aitbc_shared"


def _load_shared():
    """Load aitbc_shared from the worktree package dir once per session.

    Must NOT be per-test: the models use ``extend_existing=True`` on the
    global SQLModel metadata, so re-executing the module re-registers the
    same tables and duplicates their indexes — the second ``create_all``
    then fails on "index already exists".
    """
    spec = importlib.util.spec_from_file_location(
        "aitbc_shared", SHARED_PKG / "__init__.py", submodule_search_locations=[str(SHARED_PKG)]
    )
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules["aitbc_shared"] = mod
    spec.loader.exec_module(mod)
    return mod


shared = _load_shared()


def test_database_url_is_required(tmp_path) -> None:
    """No argument -> TypeError; there is no silent CWD sqlite fallback."""
    import aitbc_shared.orm as orm_mod

    for fn in (shared.get_engine, shared.init_db, shared.get_session, orm_mod.session_scope):
        with pytest.raises(TypeError):
            fn()  # type: ignore[call-arg]


def test_init_db_creates_only_own_tables(tmp_path) -> None:
    """A foreign SQLModel registered on the global metadata must NOT be
    created by init_db — the unscoped create_all used to make it."""

    class ForeignWidget(SQLModel, table=True):
        __tablename__ = "foreign_widget_3272"
        id: int | None = Field(default=None, primary_key=True)

    db = tmp_path / "shared.db"
    shared.init_db(f"sqlite:///{db}")

    import sqlite3

    with sqlite3.connect(db) as conn:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert {"marketplaceoffer", "job_payments", "payment_escrows"} <= tables
    assert "foreign_widget_3272" not in tables


def test_engine_cache_keyed_by_url(tmp_path) -> None:
    e1 = shared.get_engine(f"sqlite:///{tmp_path}/a.db")
    e2 = shared.get_engine(f"sqlite:///{tmp_path}/a.db")
    e3 = shared.get_engine(f"sqlite:///{tmp_path}/b.db")
    assert e1 is e2
    assert e1 is not e3


def test_sqlite_pragmas_applied(tmp_path) -> None:
    engine = shared.get_engine(f"sqlite:///{tmp_path}/wal.db")
    with engine.connect() as conn:
        mode = conn.exec_driver_sql("PRAGMA journal_mode").scalar()
    assert mode == "wal"
