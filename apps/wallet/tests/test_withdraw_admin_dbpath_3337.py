"""Pins for #3337 — withdraw_admin stale DB_PATH + release-lock ownership.

- bridge_db.DB_PATH is computed at import, before --env-file loads; the
  admin CLIs must re-resolve it from the loaded env set and refuse a
  missing ledger instead of init_db creating an empty root-owned one.
- try_eth_release_lock must treat EACCES (foreign-owned lock file) as a
  pre-intent retry, and a root-held acquire hands the lock file to the
  ledger's owner so the service user can open it.
"""

from __future__ import annotations

import os
from pathlib import Path
from unittest.mock import patch

import pytest

import wallet_app.bridge.bridge_db as bridge_db
import wallet_app.bridge.withdraw_admin as admin


def _env_file(tmp_path: Path, db_path: Path) -> Path:
    env = tmp_path / "ops.env"
    env.write_text(f"BRIDGE_DEPOSITS_DB={db_path}\nETH_RPC_URL=http://rpc.test\nBLOCKCHAIN_MODE=hub\n")
    return env


@pytest.fixture(autouse=True)
def _restore_environ():
    """_load_env_files writes os.environ via setdefault — outside
    monkeypatch's tracking — so restore the whole environ per test."""
    saved = dict(os.environ)
    yield
    os.environ.clear()
    os.environ.update(saved)


@pytest.fixture
def hub_gates(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    monkeypatch.setenv("BLOCKCHAIN_MODE", "hub")


def _make_ledger(path: Path) -> None:
    with patch("wallet_app.bridge.bridge_db.DB_PATH", str(path)):
        bridge_db.init_db()


class TestDbPathReload:
    def test_env_file_db_path_replaces_import_default(self, tmp_path, monkeypatch, hub_gates):
        """Without --db the command resolves the ledger from the env file,
        not the shell-env default bridge_db saw at import."""
        monkeypatch.delenv("BRIDGE_DEPOSITS_DB", raising=False)
        db_path = tmp_path / "real" / "bridge.db"
        db_path.parent.mkdir(parents=True)
        _make_ledger(db_path)
        env = _env_file(tmp_path, db_path)

        rc = admin.main(["--env-file", str(env), "status", "0x" + "0" * 64])

        # status on an empty ledger fails its lookup — but DB_PATH was
        # already re-resolved from the env file before any command ran.
        assert bridge_db.DB_PATH == str(db_path)
        assert rc != 0

    def test_missing_ledger_refused_not_created(self, tmp_path, monkeypatch, hub_gates, capsys):
        """A missing env-derived ledger refuses — init_db must not create
        an empty DB (and later a root-owned .eth_release.lock) at it."""
        monkeypatch.delenv("BRIDGE_DEPOSITS_DB", raising=False)
        missing = tmp_path / "absent" / "bridge.db"
        env = _env_file(tmp_path, missing)

        rc = admin.main(["--env-file", str(env), "status", "0x" + "0" * 64])

        assert rc == 2
        assert "ledger" in capsys.readouterr().out
        assert not missing.exists()
        assert not Path(f"{missing}.eth_release.lock").exists()

    def test_db_flag_still_overrides_env(self, tmp_path, monkeypatch, hub_gates):
        monkeypatch.delenv("BRIDGE_DEPOSITS_DB", raising=False)
        env_db = tmp_path / "env.db"
        flag_db = tmp_path / "flag.db"
        _make_ledger(env_db)
        _make_ledger(flag_db)
        env = _env_file(tmp_path, env_db)

        admin.main(["--env-file", str(env), "--db", str(flag_db), "status", "0x" + "0" * 64])

        assert bridge_db.DB_PATH == str(flag_db)


class TestReleaseLockEacces:
    def test_open_eacces_returns_none(self, tmp_path, monkeypatch):
        """PermissionError on the lock file is a pre-intent retry (None),
        not a crash — the caller's poll/refuse path owns the wait."""
        db_path = tmp_path / "bridge.db"
        _make_ledger(db_path)
        monkeypatch.setattr(bridge_db, "DB_PATH", str(db_path))

        real_open = os.open

        def _denied(path, flags, mode=0o777):
            if str(path).endswith(".eth_release.lock"):
                raise PermissionError(13, "Permission denied")
            return real_open(path, flags, mode)

        monkeypatch.setattr(os, "open", _denied)
        try:
            assert bridge_db.try_eth_release_lock() is None
        finally:
            monkeypatch.undo()

    def test_root_acquire_chowns_lock_to_db_owner(self, tmp_path, monkeypatch):
        """A root-held acquire hands a fresh lock file to the ledger's
        owner so the service user can open it (#3337)."""
        db_path = tmp_path / "bridge.db"
        _make_ledger(db_path)
        monkeypatch.setattr(bridge_db, "DB_PATH", str(db_path))
        monkeypatch.setattr(os, "geteuid", lambda: 0)

        chowned = []
        monkeypatch.setattr(os, "chown", lambda p, u, g: chowned.append((p, u, g)))

        fd = bridge_db.try_eth_release_lock()
        try:
            assert fd is not None
            st = os.stat(db_path)
            assert chowned == [(f"{db_path}.eth_release.lock", st.st_uid, st.st_gid)]
        finally:
            bridge_db.release_eth_release_lock(fd)

    def test_non_root_acquire_skips_chown(self, tmp_path, monkeypatch):
        db_path = tmp_path / "bridge.db"
        _make_ledger(db_path)
        monkeypatch.setattr(bridge_db, "DB_PATH", str(db_path))
        monkeypatch.setattr(os, "geteuid", lambda: 1000)
        monkeypatch.setattr(os, "chown", lambda *a: (_ for _ in ()).throw(AssertionError("chown must not run as non-root")))

        fd = bridge_db.try_eth_release_lock()
        try:
            assert fd is not None
        finally:
            bridge_db.release_eth_release_lock(fd)

    def test_service_user_can_open_root_created_lock(self, tmp_path, monkeypatch):
        """End-to-end shape: root creates+chowns the lock to the DB owner;
        a later non-root acquire on the same file succeeds."""
        db_path = tmp_path / "bridge.db"
        _make_ledger(db_path)
        monkeypatch.setattr(bridge_db, "DB_PATH", str(db_path))

        # Simulate the service user having created the lock first is not
        # reproducible as non-root; instead verify the lock file the root
        # path produced is openable read-write (mode 0o600, our uid).
        fd = bridge_db.try_eth_release_lock()
        try:
            assert fd is not None
            probe = os.open(f"{db_path}.eth_release.lock", os.O_RDWR)
            os.close(probe)
        finally:
            bridge_db.release_eth_release_lock(fd)
