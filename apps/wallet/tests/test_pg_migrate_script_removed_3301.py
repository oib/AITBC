"""#3301 pins: the dead PostgreSQL migration script stays deleted.

migrate_to_postgresql.py carried a hardcoded credential-shaped DSN,
dropped target tables unconditionally on every run, migrated only
wallet_ledger.db (not keystore.db or the bridge tables), and described a
cut-over the daemon cannot perform — there is no PostgreSQL code path.
"""

from __future__ import annotations

from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parents[1] / "scripts"


def test_migrate_script_absent() -> None:
    assert not (SCRIPTS_DIR / "migrate_to_postgresql.py").exists()


def test_no_postgresql_adapter_path() -> None:
    # The daemon is SQLite-only; no settings/adapter references PostgreSQL.
    src = Path(__file__).resolve().parents[1] / "src" / "wallet_app"
    offenders = [
        p
        for p in src.rglob("*.py")
        if "postgres" in p.read_text(errors="ignore").lower() or "psycopg" in p.read_text(errors="ignore").lower()
    ]
    assert offenders == []
