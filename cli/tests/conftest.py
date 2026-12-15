"""Pytest configuration for CLI tests.

Ensures both the CLI directory and the project root are on sys.path so
that imports like `aitbc_cli.commands.explorer` and `aitbc.aitbc_logging`
resolve correctly.
"""

import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
CLI_DIR = Path(__file__).resolve().parent.parent

for p in (str(PROJECT_ROOT), str(CLI_DIR)):
    if p not in sys.path:
        sys.path.insert(0, p)


# Dead endpoints so any code path that skips the mocks fails fast instead of
# waiting on a wallet daemon or node that CI does not run. Scoped to this
# suite via monkeypatch (restored per test) — the required gate runs every
# suite in one pytest process, so a module-level setdefault would leak into
# other suites or silently lose to an earlier conftest's value.
import pytest as _pytest_dead


@_pytest_dead.fixture(autouse=True)
def _dead_rpc_endpoints(monkeypatch, tmp_path):
    monkeypatch.setenv("WALLET_URL", "http://127.0.0.1:1")
    monkeypatch.setenv("BLOCKCHAIN_RPC_URL", "http://127.0.0.1:1")
    # Pin config resolution away from ambient files: without a cwd
    # ./.aitbc.yaml, default_config_path() falls back to ~/.aitbc.yaml,
    # whose yaml keys are init kwargs that outrank the dead env vars above —
    # on a live node that silently pointed tests at the real hub RPC (#2745).
    monkeypatch.setenv("AITBC_CONFIG_FILE", str(tmp_path / "absent.aitbc.yaml"))


# Signing-related env vars must not leak into CLI tests: a developer machine
# with AITBC_DEFAULT_WALLET set would otherwise flip unsigned-path tests into
# wallet loads and abort them.
import pytest as _pytest


@_pytest.fixture(autouse=True)
def _clean_signing_env(monkeypatch):
    for var in (
        "AITBC_DEFAULT_WALLET",
        "AITBC_MARKET_WALLET",
        "AITBC_WALLET_PASSWORD",
        "SHOP_WALLET_ADDRESS",
        "AGENT_ID",
        # Modules such as aitbc_cli.commands.coin_requests load /etc/aitbc/*.env
        # into os.environ at import time — on a live node that leaks the real
        # CHAIN_ID into tests that exercise chain-id resolution.
        "CHAIN_ID",
        # Import-time env loads (e.g. coin_requests reading blockchain.env)
        # leak a live node's bridge DB path into --bridge-db's default.
        "BRIDGE_DEPOSITS_DB",
    ):
        monkeypatch.delenv(var, raising=False)


@_pytest.fixture(autouse=True)
def _coin_ledger_is_local(monkeypatch):
    """coin-requests reads use the local ledger path in this suite (#4412).

    Production picks hub-vs-local from the configured ledger path; suites
    that exercise the local sqlite/mock path pin it here. Hub-read pins
    patch ``_reads_from_hub``/``ledger_is_configured`` themselves.
    """
    monkeypatch.setattr("aitbc.db.ledger_is_configured", lambda: True)


# market's once-per-process mismatch warnings (#2444) would otherwise leak
# their dedupe set across tests in the same pytest process.
@_pytest.fixture(autouse=True)
def _reset_market_mismatch_dedupe():
    try:
        from aitbc_cli.commands import market as _market_mod
    except ImportError:
        return
    _market_mod._MISMATCH_WARNED.clear()
    yield
    _market_mod._MISMATCH_WARNED.clear()


# Same for config's once-per-process ambient-config warning dedupe (#2444).
@_pytest.fixture(autouse=True)
def _reset_ambient_config_dedupe():
    from aitbc_cli import config as _config_mod

    _config_mod._AMBIENT_CONFIG_WARNED.clear()
    yield
    _config_mod._AMBIENT_CONFIG_WARNED.clear()


@_pytest.fixture(autouse=True)
def _isolated_credential_store(monkeypatch, tmp_path):
    """Pin AuthManager's store away from the host's real credentials (#4758).

    ``AuthManager()`` defaults to ``~/.aitbc/credentials.json`` (or the OS
    keyring). On a fleet node or an operator workstation that file holds a
    real — usually expired — admin JWT, so any command path that resolves
    ``credential="admin"`` aborts with ExpiredAdminToken or leaks a
    near-expiry warning into captured output. Tests that exercise the store
    itself pass ``store_path=`` or patch ``_DEFAULT_STORE``/``_resolve_keyring``
    themselves; their later monkeypatch wins over this fixture's.
    """
    from aitbc_cli import auth as _auth_mod

    monkeypatch.setattr(_auth_mod, "_DEFAULT_STORE", tmp_path / "credentials.json")
    monkeypatch.setattr(_auth_mod, "_resolve_keyring", lambda: None)
