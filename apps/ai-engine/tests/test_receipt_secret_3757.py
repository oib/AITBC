"""Pins for AUDIT-AI-RECEIPT-PUBLIC-DEFAULT-SECRET-1 (#3757).

Job receipts were HMAC-signed with a public literal fallback
(``AITBC_AI_RECEIPT_SECRET`` defaulted to ``"example-receipt-secret"`` in
the source), so anyone could produce the service's own signature for any
result — and nothing verifies receipts. The secret is now required when
the executor runs: no shipped default, startup fails closed, and signing
without it raises.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import sys
import tempfile
from pathlib import Path

import pytest

_DB_DIR = Path(tempfile.mkdtemp(prefix="aitbc_ai_receipt_test_"))
os.environ.setdefault("AI_SERVICE_DATABASE_URL", f"sqlite+aiosqlite:///{_DB_DIR / 'ai_receipt.db'}")
os.environ["AITBC_AI_CLIENT_KEYS"] = "test-key-a:tenant-a,test-key-b:tenant-b"
os.environ["AITBC_AI_EXECUTE_JOBS"] = "false"
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "examples" / "src"))

from aitbc_ai import executor  # noqa: E402


def test_no_public_default_secret_in_source() -> None:
    """The literal fallback must be gone from the shipped source."""
    src = Path(executor.__file__).read_text()
    assert "example-receipt-secret" not in src


def test_receipt_secret_requires_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AITBC_AI_RECEIPT_SECRET", raising=False)
    with pytest.raises(RuntimeError, match="AITBC_AI_RECEIPT_SECRET"):
        executor.receipt_secret()


def test_receipt_signature_uses_operator_secret(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AITBC_AI_RECEIPT_SECRET", "operator-provided-key")
    sig = executor.receipt_signature("job-1", "miner-1", {"output": "x"})
    payload = f"job-1:miner-1:{json.dumps({'output': 'x'}, sort_keys=True, separators=(',', ':'))}"
    expected = hmac.new(b"operator-provided-key", payload.encode(), hashlib.sha256).hexdigest()
    assert sig == expected


def test_signature_differs_from_forged_public_default(monkeypatch: pytest.MonkeyPatch) -> None:
    """A signature made with the operator secret must not equal one an
    attacker could mint with the old public literal."""
    monkeypatch.setenv("AITBC_AI_RECEIPT_SECRET", "operator-provided-key")
    sig = executor.receipt_signature("job-1", "miner-1", {"output": "x"})
    payload = f"job-1:miner-1:{json.dumps({'output': 'x'}, sort_keys=True, separators=(',', ':'))}"
    forged = hmac.new(b"example-receipt-secret", payload.encode(), hashlib.sha256).hexdigest()
    assert sig != forged


@pytest.mark.asyncio
async def test_startup_fails_closed_without_secret(monkeypatch: pytest.MonkeyPatch) -> None:
    """With the executor enabled and no receipt secret, app startup must
    raise rather than come up signing with a public key."""
    from aitbc_ai import main as ai_main

    monkeypatch.setenv("AITBC_AI_EXECUTE_JOBS", "true")
    monkeypatch.delenv("AITBC_AI_RECEIPT_SECRET", raising=False)
    with pytest.raises(RuntimeError, match="AITBC_AI_RECEIPT_SECRET"):
        async with ai_main._lifespan(ai_main.app):  # noqa: SLF001
            pass
