"""#4088: leftover stubs removed — no unchecked replication proof, no dead
database setting, and the app version tracks the package version."""

from __future__ import annotations

import tomllib
from pathlib import Path

from memory_app.config import Settings
from memory_app.main import APP_VERSION, app
from memory_app.service import MemoryStore

REPO_ROOT = Path(__file__).resolve().parents[3]


def test_no_unchecked_replicate_proof() -> None:
    # replicate() used to return a VALID proof for any existing blob with
    # an empty signature/nonce and no node contacted — worse than
    # UNVERIFIED. Deleted until a real challenge exists.
    assert not hasattr(MemoryStore, "replicate")


def test_no_dead_database_setting() -> None:
    # The shared ServiceSettings base provides `database`; memory's own
    # MemoryDatabaseConfig subclass + db_filename override was dead weight.
    import memory_app.config as config_module
    from aitbc_shared import DatabaseConfig

    assert not hasattr(config_module, "MemoryDatabaseConfig")
    assert Settings.model_fields["database"].annotation is DatabaseConfig


def test_app_version_matches_root_package() -> None:
    declared = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text())["project"]["version"]
    assert APP_VERSION == declared
    assert app.version == declared
