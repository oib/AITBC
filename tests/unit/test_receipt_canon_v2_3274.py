"""#3274 — receipt canonicalisation v2 + sibling metadata fixes.

Three defects from the audit:

1. ``aitbc_crypto.receipt.canonical_json`` filtered ``None`` out of
   *lists* as well as dict values, so ``["x", None, "y"]`` and
   ``["x", "y"]`` produced identical canonical bytes — two different
   payloads, one hash, one valid signature. Canonicalisation is now
   versioned on the receipt's own ``version`` field: major >= 2 keeps
   ``None`` list items, everything else keeps the legacy rules so
   already-issued receipts still verify.
2. ``aitbc_errors.__all__`` omitted ``AmbiguousRequestError`` — the class
   existed and ``aitbc.exceptions`` re-exported it, but
   ``from aitbc_errors import *`` silently dropped it.
3. ``packages/py/aitbc-crypto/src/__init__.py`` was a stray file outside
   the package dir — dead weight that only pretended to be a package
   root.

The worktree ``aitbc_crypto``/``aitbc_errors`` modules are loaded by
file path: the venv's editable installs point at the main checkout,
which lags this branch until merge.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest
from nacl.signing import SigningKey

REPO_ROOT = Path(__file__).resolve().parents[2]
CRYPTO_SRC = REPO_ROOT / "packages/py/aitbc-crypto/src/aitbc_crypto"
ERRORS_SRC = REPO_ROOT / "packages/py/aitbc-errors/src/aitbc_errors"


def _load_package(name: str, pkg_dir: Path):
    """Load a package from an explicit src dir, shadowing any installed
    copy for the duration of the test."""
    saved = {k: sys.modules[k] for k in list(sys.modules) if k == name or k.startswith(name + ".")}
    for k in list(saved):
        sys.modules.pop(k)
    spec = importlib.util.spec_from_file_location(name, pkg_dir / "__init__.py", submodule_search_locations=[str(pkg_dir)])
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod, saved


@pytest.fixture()
def crypto():
    mod, saved = _load_package("aitbc_crypto", CRYPTO_SRC)
    yield mod
    for k in [k for k in sys.modules if k == "aitbc_crypto" or k.startswith("aitbc_crypto.")]:
        sys.modules.pop(k)
    sys.modules.update(saved)


@pytest.fixture()
def errors_pkg():
    mod, saved = _load_package("aitbc_errors", ERRORS_SRC)
    yield mod
    for k in [k for k in sys.modules if k == "aitbc_errors" or k.startswith("aitbc_errors.")]:
        sys.modules.pop(k)
    sys.modules.update(saved)


def _payload(version: str | None, items: list) -> dict:
    p = {"receipt_id": "r1", "job_id": "j1", "items": items}
    if version is not None:
        p["version"] = version
    return p


def test_v2_keeps_none_list_items(crypto) -> None:
    out = crypto.canonical_json(_payload("2.0", ["x", None, "y"]))
    assert "null" in out
    # sorted keys: items before receipt_id/job_id/version
    assert out.index("null") < out.index('"y"')


def test_v1_and_unversioned_keep_legacy_drop(crypto) -> None:
    for version in ("1.0", "1", None):
        out = crypto.canonical_json(_payload(version, ["x", None, "y"]))
        assert "null" not in out
        assert out == crypto.canonical_json(_payload(version, ["x", "y"]))


def test_v2_none_dict_values_still_dropped(crypto) -> None:
    out = crypto.canonical_json({"version": "2.0", "a": None, "b": {"c": None, "d": 1}})
    assert out == '{"b":{"d":1},"version":"2.0"}'


def test_v2_list_none_collision_is_gone(crypto) -> None:
    """The audit's exact case: two payloads that hashed identically."""
    a = crypto.receipt_hash(_payload("2.0", ["x", None, "y"]))
    b = crypto.receipt_hash(_payload("2.0", ["x", "y"]))
    assert a != b
    # ...while under v1 they still collide (documenting why the bump matters)
    assert crypto.receipt_hash(_payload("1.0", ["x", None, "y"])) == crypto.receipt_hash(_payload("1.0", ["x", "y"]))


def test_sign_verify_roundtrip_v2(crypto) -> None:
    payload = _payload("2.0", ["x", None, "y"])
    key = SigningKey.generate()
    sig = crypto.ReceiptSigner(key.encode()).sign(payload)
    assert crypto.ReceiptVerifier(key.verify_key.encode()).verify(payload, sig)
    tampered = dict(payload, items=["x", "y"])
    assert not crypto.ReceiptVerifier(key.verify_key.encode()).verify(tampered, sig)


def test_v1_receipt_still_verifies(crypto) -> None:
    """Backward compatibility: receipts issued before the bump keep
    verifying under the legacy canon."""
    payload = _payload("1.0", ["x", None, "y"])
    key = SigningKey.generate()
    sig = crypto.ReceiptSigner(key.encode()).sign(payload)
    assert crypto.ReceiptVerifier(key.verify_key.encode()).verify(payload, sig)


def test_ambiguous_request_error_in_all(errors_pkg) -> None:
    assert "AmbiguousRequestError" in errors_pkg.__all__
    assert hasattr(errors_pkg, "AmbiguousRequestError")


def test_no_stray_src_init() -> None:
    assert not (REPO_ROOT / "packages/py/aitbc-crypto/src/__init__.py").exists()


def test_coordinator_emits_canon_v2() -> None:
    """The only receipt producer must declare v2 or the fix is dead code."""
    src = (REPO_ROOT / "apps/coordinator-api/src/coordinator_api/contexts/infrastructure/services/receipts.py").read_text()
    assert '"version": "2.0"' in src
    assert '"version": "1.0"' not in src
