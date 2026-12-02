"""Pin tests for MEM-CRYPTO-LAZY-RESIDUAL-1 (#3862).

``wallet_crypto`` sat on the coordinator-api wallet import path with
top-level ``cryptography`` imports (Fernet/PBKDF2HMAC/hashes), so every
worker paid the ~8-15 MiB RSS cost even when no wallet encryption ever ran.
#3850 lazified the ``aitbc.crypto``/``aitbc.security`` copies; this is the
residual coordinator-api module. Imports are now function-local and the one
class-level use (``SecurityConfig.PBKDF2_ALGORITHM``) resolves through a
descriptor on first access.

Each check runs in a fresh subprocess because the pytest process itself may
already have ``cryptography`` resident — the pin is about what *importing
these modules* pulls in.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[3]

# Modules that must stay cryptography-free at import time.
_LAZY_MODULES = [
    "coordinator_api.contexts.wallet.services.wallet_crypto",
    "coordinator_api.contexts.wallet.services.secure_wallet_service",
    "coordinator_api.contexts.wallet",
]

_CRYPTO_CHECK = "import sys\nloaded = sorted(m for m in sys.modules if m == 'cryptography' or m.startswith('cryptography.'))\nassert not loaded, f'cryptography imported eagerly: {loaded}'\n"


def _run(code: str) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    pythonpath = os.pathsep.join([str(_REPO_ROOT), str(_REPO_ROOT / "apps/coordinator-api/src"), env.get("PYTHONPATH", "")])
    env["PYTHONPATH"] = pythonpath
    return subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        env=env,
        cwd=_REPO_ROOT,
        timeout=180,
    )


@pytest.mark.parametrize("module", _LAZY_MODULES)
def test_cryptography_not_imported(module: str) -> None:
    """Importing the wallet modules must not load ``cryptography``."""
    code = f"import importlib\nimportlib.import_module({module!r})\n{_CRYPTO_CHECK}"
    result = _run(code)
    assert result.returncode == 0, result.stderr


def test_functional_roundtrip_and_descriptor() -> None:
    """Lazy imports must not break encrypt/decrypt, and the descriptor must
    resolve ``SecurityConfig.PBKDF2_ALGORITHM`` to ``hashes.SHA256``."""
    code = (
        "from coordinator_api.contexts.wallet.services.wallet_crypto import (\n"
        "    SecurityConfig, decrypt_private_key, derive_secure_key, encrypt_private_key,\n"
        ")\n"
        "from cryptography.hazmat.primitives import hashes\n"
        "assert SecurityConfig.PBKDF2_ALGORITHM is hashes.SHA256\n"
        "blob = encrypt_private_key('0x' + 'ab' * 32, 'a-strong-password-123')\n"
        "assert decrypt_private_key(blob, 'a-strong-password-123') == '0x' + 'ab' * 32\n"
        "key, salt = derive_secure_key('pw')\n"
        "assert len(key) > 0 and len(salt) == 32\n"
        "import sys\n"
        "assert any(m.startswith('cryptography') for m in sys.modules)\n"
    )
    result = _run(code)
    assert result.returncode == 0, result.stderr
