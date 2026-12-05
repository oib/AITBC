"""AUDIT-MM-ENCRYPTION-AT-REST-FAILS-OPEN-1 (#4086).

With ``MEMORY_MASTER_KEY`` set, a failed Fernet initialisation used to
log one warning and run in plaintext — ``/store`` answered 201 while
blobs sat unencrypted. A configured-but-unusable key now refuses to
construct the store, so the service cannot start serving plaintext
under a key the operator believes is protecting data.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

_SRC = str(Path(__file__).resolve().parents[1] / "src")
if _SRC not in sys.path:
    sys.path.insert(0, _SRC)

from memory_app.config import settings  # noqa: E402
from memory_app.service import MemoryStore  # noqa: E402


def test_unset_key_still_runs_plaintext_with_warning(monkeypatch: pytest.MonkeyPatch) -> None:
    """No key configured: plaintext mode is the documented posture."""
    monkeypatch.setattr(settings, "memory_master_key", None)
    store = MemoryStore()
    assert store._fernet is None


def test_valid_key_encrypts_at_rest(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "memory_master_key", "test-master-key-4086")
    store = MemoryStore()
    assert store._fernet is not None
    blob = store.store_blob("enc-owner", b"secret bytes", {})
    record = store._store[blob.content_address]
    assert record["encrypted"] is True
    assert record["stored_data"] != b"secret bytes"
    data, _ = store.retrieve_blob(blob.content_address, "enc-owner")
    assert data == b"secret bytes"


def test_broken_fernet_import_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    """Block the Fernet import: a configured key must refuse, not degrade."""
    monkeypatch.setattr(settings, "memory_master_key", "test-master-key-4086")
    monkeypatch.setitem(sys.modules, "cryptography.fernet", None)
    with pytest.raises(RuntimeError, match="MEMORY_MASTER_KEY"):
        MemoryStore()


def test_fernet_constructor_failure_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    """A Fernet() that raises (e.g. bad derived key material) fails closed too."""
    import cryptography.fernet as fernet_mod

    monkeypatch.setattr(settings, "memory_master_key", "test-master-key-4086")

    class _Boom:
        def __init__(self, *a, **k):
            raise ValueError("bad key")

    monkeypatch.setattr(fernet_mod, "Fernet", _Boom)
    with pytest.raises(RuntimeError, match="MEMORY_MASTER_KEY"):
        MemoryStore()
