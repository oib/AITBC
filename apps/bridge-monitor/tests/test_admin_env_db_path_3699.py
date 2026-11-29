"""#3699 AUDIT-BM-ADMIN-ENV-FILE-DB-PATH-IGNORED-1 pins.

``admin.py`` imports ``.storage`` at module load, which computes
``DATA_DIR``/``DB_PATH`` once — before ``--env-file`` is read. An env
file pointing ``BRIDGE_DEPOSITS_DB`` at a copied ledger used to be
silently ignored: ``list`` showed the live ledger and mutating commands
wrote it. ``storage.refresh_paths()`` now re-resolves after the env load,
and mutating commands echo the resolved ledger path.
"""

import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", ".."))

from bridge_monitor import admin, storage  # noqa: E402
from bridge_monitor.storage import BridgeDepositStatus  # noqa: E402


@pytest.fixture
def copy_ledger(tmp_path, monkeypatch):
    """A seeded 'copied' ledger plus an env file selecting it, while the
    process environment's AITBC_DATA_DIR points at an empty scratch dir —
    the auditor's repro shape."""
    copy_db = tmp_path / "copy" / "bridge_deposits.db"
    empty_dir = tmp_path / "empty"
    empty_dir.mkdir(parents=True)
    orig_paths = (storage.DATA_DIR, storage.DB_PATH)

    # Seed the copy through the storage API.
    monkeypatch.setattr(storage, "DB_PATH", str(copy_db))
    storage.init_db()
    storage.create_deposit("0xcopyrow", "0xfrom", "1.0", "0x" + "d" * 40)
    storage.update_deposit("0xcopyrow", status=BridgeDepositStatus.FUNDING, error_message="seeded")

    env_file = tmp_path / "copy.env"
    env_file.write_text(f"BRIDGE_DEPOSITS_DB={copy_db}\n")

    monkeypatch.setenv("AITBC_DATA_DIR", str(empty_dir))
    monkeypatch.delenv("BRIDGE_DEPOSITS_DB", raising=False)
    monkeypatch.setattr(sys, "argv", ["bridge-admin", "list", "--json", "--env-file", str(env_file)])

    # admin.main() -> refresh_paths() rebinds storage.DATA_DIR/DB_PATH and
    # _load_env_file writes BRIDGE_DEPOSITS_DB into the real environ —
    # none of that goes through monkeypatch, so restore by hand.
    yield copy_db, env_file
    storage.DATA_DIR, storage.DB_PATH = orig_paths
    os.environ.pop("BRIDGE_DEPOSITS_DB", None)


def _run_admin(*argv: str) -> int:
    monkeypatch_argv = ["bridge-admin", *argv]
    old = sys.argv
    sys.argv = monkeypatch_argv
    try:
        return admin.main()
    finally:
        sys.argv = old


def test_env_file_db_path_is_honoured(copy_ledger, capsys):
    """`list --env-file` must read the copy's rows, not the default DB."""
    copy_db, _ = copy_ledger
    rc = admin.main()
    out = capsys.readouterr().out
    assert rc == 0
    assert "0xcopyrow" in out, f"env-file ledger not used; output: {out[:400]}"


def test_mutating_command_echoes_resolved_ledger(copy_ledger, capsys):
    """A mutating command names the ledger it will touch."""
    copy_db, env_file = copy_ledger
    rc = _run_admin("write-off", "0xmissing", "--reason", "probe", "--env-file", str(env_file))
    err = capsys.readouterr().err
    assert rc != 0  # unknown tx_hash
    assert f"ledger: {copy_db}" in err


def test_refresh_paths_follows_env(monkeypatch, tmp_path):
    """Unit-level: refresh_paths re-reads AITBC_DATA_DIR/DATA_DIR/
    BRIDGE_DEPOSITS_DB exactly like import-time resolution."""
    orig = (storage.DATA_DIR, storage.DB_PATH)
    try:
        monkeypatch.setenv("AITBC_DATA_DIR", str(tmp_path / "d1"))
        monkeypatch.delenv("BRIDGE_DEPOSITS_DB", raising=False)
        storage.refresh_paths()
        assert storage.DB_PATH == str(tmp_path / "d1" / "data" / "bridge_deposits.db")

        custom = tmp_path / "elsewhere" / "x.db"
        monkeypatch.setenv("BRIDGE_DEPOSITS_DB", str(custom))
        storage.refresh_paths()
        assert storage.DB_PATH == str(custom)
    finally:
        storage.DATA_DIR, storage.DB_PATH = orig
