"""DATA-LAYOUT: ``BRIDGE_DEPOSITS_DB`` env override resolves identically in
every consumer of the bridge ledger, and every consumer falls back to the
*same* default it used before the override existed.

The ledger is a shared multi-consumer database. If one consumer misses the
override during a later migration it silently recreates an empty ledger at
the old path (``sqlite3.connect()`` creates the file) — split-brain with no
error. This table is the single list that pins the default: since
DATA-LAYOUT-2 it is ``DATA_DIR/data/bridge_deposits.db``.

The exchange service's ``_check_bridge_storage`` consumer was removed in
#3234 together with the dead bridge handlers — the exchange no longer opens
the ledger at all.
"""

from __future__ import annotations

import importlib.util
import os
import sqlite3
import sys
from dataclasses import dataclass
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]

# `aitbc` (constants, logging) is imported by the exchange handler. The
# repo-root conftest already puts blockchain-node/src on sys.path; doing it
# here too keeps this module runnable standalone.
_AITBC_SRC = str(REPO_ROOT / "apps" / "blockchain-node" / "src")
if _AITBC_SRC not in sys.path:
    sys.path.insert(0, _AITBC_SRC)
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

ENV_VAR = "BRIDGE_DEPOSITS_DB"
DEFAULT_NAME = "bridge_deposits.db"


def _load_standalone(name: str, rel_path: str):
    """Exec a stdlib-only module straight from the file under test.

    Deliberately bypasses any editable install — from a worktree,
    ``import wallet_app`` would resolve to the primary checkout and the
    test would pass against a tree that is not the one being changed.
    """
    spec = importlib.util.spec_from_file_location(name, REPO_ROOT / rel_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _mk_ledger(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    try:
        conn.execute("CREATE TABLE eth_deposits (id INTEGER)")
        conn.commit()
    finally:
        conn.close()


@dataclass(frozen=True)
class Consumer:
    """One bridge-ledger consumer and how it resolves the path.

    kind "module": file exec exposes ``DB_PATH`` (import-time resolution).
    """

    label: str
    rel_path: str
    kind: str


# The complete consumer table. Add a row for every new code path that opens
# the ledger; DATA-LAYOUT-2 flips the expected default here.
CONSUMERS = [
    Consumer("bridge_monitor.storage.DB_PATH", "apps/bridge-monitor/src/bridge_monitor/storage.py", "module"),
    Consumer("wallet_app.bridge.bridge_db.DB_PATH", "apps/wallet/src/wallet_app/bridge/bridge_db.py", "module"),
]


def _resolve(consumer: Consumer, monkeypatch: pytest.MonkeyPatch, env_path) -> str:
    if env_path is None:
        monkeypatch.delenv(ENV_VAR, raising=False)
    else:
        monkeypatch.setenv(ENV_VAR, env_path)
    monkeypatch.delenv("AITBC_DATA_DIR", raising=False)
    monkeypatch.delenv("DATA_DIR", raising=False)
    mod = _load_standalone("consumer_under_test", consumer.rel_path)
    return str(mod.DB_PATH)


def test_env_override_resolves_same_path_in_every_consumer(tmp_path, monkeypatch):
    override = tmp_path / "scratch" / "ledger.db"
    _mk_ledger(override)
    for c in CONSUMERS:
        assert _resolve(c, monkeypatch, str(override)) == str(override), c.label


def test_unset_env_resolves_existing_default(monkeypatch):
    # Both module consumers resolve AITBC_DATA_DIR/DATA_DIR/default at exec
    # time — cleared above — so their default is /var/lib/aitbc/data/<name>.
    # Pin that and assert identity.
    for c in CONSUMERS:
        resolved = _resolve(c, monkeypatch, None)
        assert resolved == os.path.join("/var/lib/aitbc", "data", DEFAULT_NAME), c.label


@pytest.mark.parametrize("blank", ["", "   ", " \t "])
def test_blank_env_is_treated_as_unset(tmp_path, monkeypatch, blank):
    """A bare ``BRIDGE_DEPOSITS_DB=`` (or whitespace) in an EnvironmentFile
    must not reach ``sqlite3.connect('')`` — that opens a private temporary
    database, a split-brain with no error. Blank is unset."""
    for c in CONSUMERS:
        resolved = _resolve(c, monkeypatch, blank)
        assert resolved == os.path.join("/var/lib/aitbc", "data", DEFAULT_NAME), c.label


def test_unset_default_is_data_dir_data_layout(monkeypatch):
    """The current default for every consumer is
    ``<data dir>/data/bridge_deposits.db`` (DATA-LAYOUT-2 flipped it
    from the top level)."""
    module_default = os.path.join("/var/lib/aitbc", "data", DEFAULT_NAME)
    for c in CONSUMERS:
        assert _resolve(c, monkeypatch, None) == module_default, c.label
