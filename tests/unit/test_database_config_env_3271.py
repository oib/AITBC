"""#3271 — DatabaseConfig env semantics.

Before this change ``DatabaseConfig`` was a ``BaseSettings`` with no
``env_prefix`` and ``env_file=".env"``: bare ``URL``/``ADAPTER``/
``DB_FILENAME``/``POOL_SIZE`` (or a CWD ``.env``) repointed the database,
a driver-qualified ``DATABASE_URL`` (``postgresql+asyncpg``) never matched
``DATABASE_ADAPTER=postgresql`` and silently fell back to SQLite, and the
env pair overwrote an explicit ``adapter=`` despite the docstring.

Now: ``env_prefix="DATABASE_"``, no ``.env`` file, base-scheme matching
that keeps the driver in the URL, the env pair stays atomic, and explicit
constructor arguments win.

The worktree ``aitbc_shared`` package is loaded by path: the venv's
editable install points at the main checkout, which lags this branch
until merge.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
SHARED_PKG = REPO_ROOT / "packages/aitbc-shared/aitbc_shared"

ENV_VARS = [
    "DATABASE_URL",
    "DATABASE_ADAPTER",
    "DATABASE_DB_FILENAME",
    "DATABASE_POOL_SIZE",
    "DATABASE_MAX_OVERFLOW",
    "DATABASE_POOL_PRE_PING",
    "URL",
    "ADAPTER",
    "DB_FILENAME",
    "POOL_SIZE",
]


def _load_shared():
    spec = importlib.util.spec_from_file_location(
        "aitbc_shared", SHARED_PKG / "__init__.py", submodule_search_locations=[str(SHARED_PKG)]
    )
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules["aitbc_shared"] = mod
    spec.loader.exec_module(mod)
    return mod


shared = _load_shared()
DatabaseConfig = shared.DatabaseConfig
ServiceSettings = shared.ServiceSettings


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for name in ENV_VARS:
        monkeypatch.delenv(name, raising=False)


def _set_pair(monkeypatch, url: str, adapter: str) -> None:
    monkeypatch.setenv("DATABASE_URL", url)
    monkeypatch.setenv("DATABASE_ADAPTER", adapter)


def test_bare_env_names_no_longer_bind(monkeypatch) -> None:
    """The hazard: a generic ``URL``/``ADAPTER`` must not repoint the DB."""
    monkeypatch.setenv("URL", "sqlite:////elsewhere/other.db")
    monkeypatch.setenv("ADAPTER", "postgresql")
    monkeypatch.setenv("DB_FILENAME", "bare_name.db")
    monkeypatch.setenv("POOL_SIZE", "99")

    cfg = DatabaseConfig()
    assert cfg.url is None
    assert cfg.adapter == "sqlite"
    assert cfg.db_filename == "service.db"
    assert cfg.pool_size == 10


def test_cwd_dotenv_ignored(monkeypatch, tmp_path) -> None:
    """A ``.env`` in the process CWD must not feed DatabaseConfig."""
    (tmp_path / ".env").write_text("DATABASE_URL=sqlite:////from/dotenv.db\nDATABASE_ADAPTER=sqlite\n")
    monkeypatch.chdir(tmp_path)
    cfg = DatabaseConfig()
    assert cfg.url is None
    assert "dotenv" not in cfg.effective_url


def test_driver_qualified_url_matches_adapter(monkeypatch) -> None:
    """``postgresql+asyncpg`` + ``DATABASE_ADAPTER=postgresql`` is honored,
    driver kept — previously dropped to a silent SQLite fallback."""
    _set_pair(monkeypatch, "postgresql+asyncpg://u:p@db.example:5432/aitbc", "postgresql")
    cfg = DatabaseConfig()
    assert cfg.url == "postgresql+asyncpg://u:p@db.example:5432/aitbc"
    assert cfg.adapter == "postgresql"
    assert cfg.effective_url == "postgresql+asyncpg://u:p@db.example:5432/aitbc"


def test_lone_database_url_inert(monkeypatch) -> None:
    """``DATABASE_URL`` without ``DATABASE_ADAPTER`` changes nothing."""
    monkeypatch.setenv("DATABASE_URL", "postgresql://db.example/aitbc")
    cfg = DatabaseConfig()
    assert cfg.url is None
    assert cfg.adapter == "sqlite"


def test_lone_database_adapter_inert(monkeypatch) -> None:
    """``DATABASE_ADAPTER`` alone must not flip to postgresql://localhost."""
    monkeypatch.setenv("DATABASE_ADAPTER", "postgresql")
    cfg = DatabaseConfig()
    assert cfg.adapter == "sqlite"
    assert cfg.effective_url.startswith("sqlite:///")


def test_mismatched_pair_inert(monkeypatch) -> None:
    _set_pair(monkeypatch, "postgresql://db.example/aitbc", "sqlite")
    cfg = DatabaseConfig()
    assert cfg.url is None
    assert cfg.adapter == "sqlite"


def test_explicit_adapter_beats_env_pair(monkeypatch) -> None:
    """The docstring promise: an explicit ``adapter=`` wins over the env pair."""
    _set_pair(monkeypatch, "postgresql://db.example/aitbc", "postgresql")
    cfg = DatabaseConfig(adapter="sqlite")
    assert cfg.adapter == "sqlite"
    assert cfg.url is None
    assert cfg.effective_url.startswith("sqlite:///")


def test_explicit_url_beats_env_pair(monkeypatch) -> None:
    _set_pair(monkeypatch, "postgresql://db.example/aitbc", "postgresql")
    cfg = DatabaseConfig(url="sqlite:////explicit.db")
    assert cfg.url == "sqlite:////explicit.db"


def test_prefixed_field_names_bind(monkeypatch) -> None:
    monkeypatch.setenv("DATABASE_DB_FILENAME", "named.db")
    monkeypatch.setenv("DATABASE_POOL_SIZE", "7")
    cfg = DatabaseConfig()
    assert cfg.db_filename == "named.db"
    assert cfg.pool_size == 7


def test_postgres_scheme_normalized(monkeypatch) -> None:
    """``postgres://`` is not a SQLAlchemy dialect — rewrite, keep driver."""
    _set_pair(monkeypatch, "postgres://u:p@h:5432/db", "postgresql")
    assert DatabaseConfig().url == "postgresql://u:p@h:5432/db"

    _set_pair(monkeypatch, "postgres+psycopg2://u:p@h/db", "postgresql")
    assert DatabaseConfig().url == "postgresql+psycopg2://u:p@h/db"


def test_service_settings_reads_env_at_construction(monkeypatch) -> None:
    """``ServiceSettings.database`` was built once at import; it must be a
    per-instance factory so env set before construction applies."""
    _set_pair(monkeypatch, "sqlite:////pair.db", "sqlite")
    settings = ServiceSettings(service_name="t")
    assert settings.database.url == "sqlite:////pair.db"
    assert settings.database.adapter == "sqlite"


def test_subclass_db_filename_still_defaults(monkeypatch) -> None:
    class Edgeish(DatabaseConfig):
        db_filename: str = "edgeish.db"

    cfg = Edgeish()
    assert cfg.db_filename == "edgeish.db"
    assert cfg.effective_url.endswith("/edgeish.db")
