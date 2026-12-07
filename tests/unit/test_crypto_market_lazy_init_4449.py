"""AUDIT-LAND-DRIFT-GAUGE-EAGER-PACKAGE-INIT-OVERFLAG-1 (#4449).

``aitbc.crypto`` and ``aitbc.market`` used to re-export their heavy service
modules eagerly, so ``import aitbc.crypto`` / ``import aitbc.market`` pulled
``transaction_service`` / ``blockchain_rpc`` (and their import graphs) for
every consumer — including the version-drift gauge's static closure, which
then flagged ~18 units that never call that code. The re-exports now follow
the repo's PEP 562 ``_LAZY_EXPORTS`` convention: the submodule loads on first
attribute/from-import access only. These pins run in fresh subprocesses (the
package may already be resident in the pytest process).
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]


def _run(code: str) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env["PYTHONPATH"] = str(REPO_ROOT) + os.pathsep + env.get("PYTHONPATH", "")
    return subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        env=env,
        cwd=REPO_ROOT,
        timeout=120,
    )


@pytest.mark.parametrize(
    "stmt",
    [
        "import aitbc.crypto",
        "import aitbc.crypto.signature_recovery",
        "from aitbc.crypto import recover_address",
        "import aitbc.market",
        "import aitbc.market.energy_pricing",
        "from aitbc.market import OfferFSM",
    ],
)
def test_heavy_submodules_not_imported_eagerly(stmt: str) -> None:
    """Package imports must leave the lazy service modules unloaded."""
    code = (
        "import sys\n"
        f"{stmt}\n"
        "heavy = [m for m in sys.modules if m in ("
        "'aitbc.crypto.transaction_service', 'aitbc.market.blockchain_rpc')]\n"
        "assert not heavy, f'heavy module imported eagerly: {heavy}'\n"
    )
    result = _run(code)
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize(
    "stmt,mod,expr",
    [
        ("from aitbc.crypto import TransactionService", "aitbc.crypto.transaction_service", "TransactionService"),
        ("from aitbc.crypto import FaucetTransactionService", "aitbc.crypto.transaction_service", "FaucetTransactionService"),
        ("import aitbc.crypto", "aitbc.crypto.transaction_service", "aitbc.crypto.TransactionService"),
        ("from aitbc.market import BlockchainRPCClient", "aitbc.market.blockchain_rpc", "BlockchainRPCClient"),
        ("import aitbc.market", "aitbc.market.blockchain_rpc", "aitbc.market.BlockchainRPCClient"),
    ],
)
def test_lazy_exports_resolve(stmt: str, mod: str, expr: str) -> None:
    """The lazy names keep working and load their owning submodule."""
    code = (
        "import sys\n"
        f"{stmt}\n"
        f"assert {expr} is not None\n"
        f"assert {mod!r} in sys.modules, 'lazy submodule was not imported'\n"
        f"assert {expr}.__module__ == {mod!r}\n"
    )
    result = _run(code)
    assert result.returncode == 0, result.stderr
