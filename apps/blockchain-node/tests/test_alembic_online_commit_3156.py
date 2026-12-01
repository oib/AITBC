"""#3156 pin: alembic online upgrades must actually commit.

``migrations/env.py`` runs ``context.run_migrations()`` inside
``context.begin_transaction()``, but for this non-transactional-DDL dialect
the SQLAlchemy 2.x connection keeps the implicit transaction opened by the
first DML (version stamps, data backfills, batch copies) open past the
``with`` block. pysqlite then rolls it back on connection close — leaving
``alembic_version`` empty and silently discarding every migration effect
after the first DML, including the ``escrow`` table created by
``c9a4f1e2b73d``. ``env.py`` now issues an explicit ``connection.commit()``
after ``run_migrations()``.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory

_APP_ROOT = Path(__file__).resolve().parents[1]
_REPO_ROOT = _APP_ROOT.parent.parent


def _pythonpath() -> str:
    parts = [str(_APP_ROOT / "src"), str(_REPO_ROOT)]
    parts += [str(d) for d in sorted((_REPO_ROOT / "packages" / "py").glob("*/src"))]
    return ":".join(parts)


def _alembic_config(db_path: Path) -> Config:
    cfg = Config(str(_APP_ROOT / "alembic.ini"))
    cfg.set_main_option("sqlalchemy.url", f"sqlite:///{db_path}")
    return cfg


def test_online_upgrade_commits_version_and_late_tables(tmp_path, monkeypatch) -> None:
    """A fresh alembic-managed DB ends at head with its version stamped and
    the escrow table present — both were silently rolled back before the fix."""
    db_path = tmp_path / "chain.db"
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{db_path}")
    monkeypatch.setenv("CHAIN_ID", "ait-testchain.local")
    monkeypatch.setenv("PYTHONPATH", _pythonpath())
    monkeypatch.chdir(_APP_ROOT)

    cfg = _alembic_config(db_path)
    command.upgrade(cfg, "head")

    head = set(ScriptDirectory.from_config(cfg).get_heads())
    with sqlite3.connect(db_path) as conn:
        versions = {row[0] for row in conn.execute("SELECT version_num FROM alembic_version")}
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert versions == head, f"alembic_version {versions} != heads {head} — upgrade effects were rolled back"
    assert "escrow" in tables
