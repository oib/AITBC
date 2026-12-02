"""MEM-CRYPTO-LAZY-1 (#3850): ``cryptography`` must not be imported eagerly.

``cryptography`` (~8-15 MiB RSS) was pulled in at module scope by
``aitbc.security.encryption`` and ``aitbc.crypto.{crypto,secrets,tenant_keys}``,
so every worker that touched ``aitbc.rate_limiting`` or ``aitbc.crypto``
(including every blockchain-node worker via ``rpc/escrow_routes.py``) paid for
it even when no encryption path ever ran. The imports are now function-local;
this test pins that in fresh subprocesses (the package may already be resident
in the pytest process, so in-process checks cannot isolate).
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]

# Statements whose import chain must leave ``cryptography`` unloaded.
LAZY_IMPORTS = [
    "import aitbc.rate_limiting",
    "import aitbc.security",
    "import aitbc.crypto",
    "from aitbc.crypto import SecretManager, TenantKeyManager",
    "from aitbc.security import encrypt_value",
]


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


@pytest.mark.parametrize("stmt", LAZY_IMPORTS)
def test_cryptography_not_imported(stmt: str) -> None:
    """Importing the public entry points must not load ``cryptography``."""
    code = (
        "import sys\n"
        f"{stmt}\n"
        "loaded = sorted(m for m in sys.modules if m == 'cryptography' or m.startswith('cryptography.'))\n"
        "assert not loaded, f'cryptography imported eagerly: {loaded}'\n"
    )
    result = _run(code)
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize(
    "stmt",
    [
        "from aitbc.crypto.crypto import encrypt_private_key, decrypt_private_key",
        "from aitbc.crypto.secrets import SecretManager",
        "from aitbc.crypto.tenant_keys import TenantKeyManager, TenantKeyPolicy",
        "from aitbc.security.encryption import derive_secure_key, encrypt_value, decrypt_value",
    ],
)
def test_submodule_imports_also_lazy(stmt: str) -> None:
    """The leaf modules themselves must stay clean too (direct-import callers)."""
    code = (
        "import sys\n"
        f"{stmt}\n"
        "loaded = sorted(m for m in sys.modules if m == 'cryptography' or m.startswith('cryptography.'))\n"
        "assert not loaded, f'cryptography imported eagerly: {loaded}'\n"
    )
    result = _run(code)
    assert result.returncode == 0, result.stderr


def test_functional_roundtrip_still_works() -> None:
    """Sanity: lazy imports must not break the actual crypto paths."""
    code = (
        "from aitbc.security.encryption import encrypt_value, decrypt_value\n"
        "blob = encrypt_value('s3cret', 'a-strong-password-123')\n"
        "assert decrypt_value(blob, 'a-strong-password-123') == 's3cret'\n"
        "import sys\n"
        "assert any(m.startswith('cryptography') for m in sys.modules)\n"
    )
    result = _run(code)
    assert result.returncode == 0, result.stderr
