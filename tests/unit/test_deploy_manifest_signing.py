"""Tests for scripts/deployment/sign-deploy-manifest.py +
verify-deploy-manifest.py (DEPLOY-MANIFEST-SIGN-1).

Fixtures only: throwaway keys generated inside the test (tmp_path files,
never a real key) and manifests built via the real create tool — same
style as test_snapshot_manifest_signing.py.
"""

import importlib.util
import json
import sys
from pathlib import Path

import pytest

eth_account = pytest.importorskip("eth_account")
from eth_account import Account  # noqa: E402

REPO_ROOT = Path(__file__).resolve().parents[2]
CREATE = REPO_ROOT / "scripts" / "deployment" / "deploy-manifest.py"
SIGN = REPO_ROOT / "scripts" / "deployment" / "sign-deploy-manifest.py"
VERIFY = REPO_ROOT / "scripts" / "deployment" / "verify-deploy-manifest.py"

COMMIT = "a" * 40
OTHER_COMMIT = "d" * 40
TREE = "b" * 64


def _load(path, name):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def creator():
    return _load(CREATE, "deploy_manifest_create")


@pytest.fixture(scope="module")
def signer():
    return _load(SIGN, "sign_deploy_manifest")


@pytest.fixture(scope="module")
def verifier():
    return _load(VERIFY, "verify_deploy_manifest")


def _keyfile(tmp_path: Path, mode: int = 0o600) -> tuple[Path, str]:
    acct = Account.create()
    p = tmp_path / "k.hex"
    h = acct.key.hex()
    p.write_text((h[2:] if h.startswith("0x") else h) + "\n")
    p.chmod(mode)
    return p, acct.address


def _artifact(tmp_path: Path, name: str = "deploy.tar.gz", data: bytes = b"tar-bytes") -> Path:
    p = tmp_path / name
    p.write_bytes(data)
    return p


def _manifest_file(creator, tmp_path: Path, artifact: Path | None = None, name: str = "m.json", **over) -> Path:
    out = tmp_path / name
    mode = over.get("mode", "archive-overlay")
    argv = [
        "--repository",
        "oib/aitbc",
        "--commit",
        over.get("commit", COMMIT),
        "--deploy-mode",
        mode,
        "--target-scope",
        over.get("scope", "sandbox-test"),
        "--tree-expected",
        TREE,
        "--target-host",
        "aitbc-test-hub",
        "--out",
        str(out),
    ]
    if mode == "archive-overlay":
        argv += ["--tree-artifact", TREE]
        if artifact is not None:
            argv += ["--artifact", str(artifact)]
    elif mode == "git-bundle" and artifact is not None:
        argv += ["--artifact", str(artifact)]
    assert creator.main(argv) == 0
    return out


def _sign_address(key: Path) -> str:
    return Account.from_key("0x" + key.read_text().strip()).address


def test_sign_then_verify_ok(signer, verifier, creator, tmp_path, capsys):
    key, addr = _keyfile(tmp_path)
    art = _artifact(tmp_path)
    mf = _manifest_file(creator, tmp_path, art)
    assert signer.main([str(mf), "--key-file", str(key)]) == 0
    signed = json.loads(mf.read_text())
    assert signed["signature"].startswith("0x") and len(signed["signature"]) == 132
    rc = verifier.main(
        [
            str(mf),
            "--trusted-address",
            addr,
            "--artifact",
            str(art),
            "--commit",
            COMMIT,
            "--target",
            "sandbox-test",
            "--host",
            "aitbc-test-hub",
        ]
    )
    out = capsys.readouterr().out
    assert rc == 0 and "signature-check OK" in out and out.strip().endswith("OK")


def test_wrong_trusted_address_fails(signer, verifier, creator, tmp_path, capsys):
    key, _ = _keyfile(tmp_path)
    mf = _manifest_file(creator, tmp_path, _artifact(tmp_path))
    signer.main([str(mf), "--key-file", str(key)])
    capsys.readouterr()
    rc = verifier.main([str(mf), "--trusted-address", Account.create().address])
    out = capsys.readouterr().out
    assert rc == 1 and "signature-check FAIL" in out and out.strip().endswith("FAIL")


def test_tampered_manifest_fails(signer, verifier, creator, tmp_path, capsys):
    key, addr = _keyfile(tmp_path)
    mf = _manifest_file(creator, tmp_path, _artifact(tmp_path))
    signer.main([str(mf), "--key-file", str(key)])
    m = json.loads(mf.read_text())
    m["commit"] = OTHER_COMMIT  # tamper after signing
    mf.write_text(json.dumps(m, indent=2, sort_keys=True))
    rc = verifier.main([str(mf), "--trusted-address", addr])
    out = capsys.readouterr().out
    assert rc == 1 and "FAIL" in out


def test_tampered_artifact_fails(signer, verifier, creator, tmp_path, capsys):
    key, addr = _keyfile(tmp_path)
    art = _artifact(tmp_path)
    mf = _manifest_file(creator, tmp_path, art)
    signer.main([str(mf), "--key-file", str(key)])
    capsys.readouterr()
    art.write_bytes(b"swapped-tar")
    rc = verifier.main([str(mf), "--trusted-address", addr, "--artifact", str(art)])
    out = capsys.readouterr().out
    assert rc == 1 and "artifact-check FAIL" in out and "sha256 mismatch" in out


def test_missing_signature_fails(verifier, creator, tmp_path, capsys):
    mf = _manifest_file(creator, tmp_path, _artifact(tmp_path))
    rc = verifier.main([str(mf)])
    out = capsys.readouterr().out
    assert rc == 1 and "no signature" in out


def test_key_file_mode_644_refused(signer, creator, tmp_path, capsys):
    key, _ = _keyfile(tmp_path, mode=0o644)
    mf = _manifest_file(creator, tmp_path, _artifact(tmp_path))
    rc = signer.main([str(mf), "--key-file", str(key)])
    out = capsys.readouterr()
    assert rc == 2 and "mode 600" in out.err


def test_already_signed_refused(signer, creator, tmp_path, capsys):
    key, _ = _keyfile(tmp_path)
    mf = _manifest_file(creator, tmp_path, _artifact(tmp_path))
    assert signer.main([str(mf), "--key-file", str(key)]) == 0
    rc = signer.main([str(mf), "--key-file", str(key)])
    assert rc == 2 and "already carries a signature" in capsys.readouterr().err


def test_kill_mid_write_leaves_old_manifest(signer, creator, tmp_path, capsys):
    """A crash during the write must not destroy the unsigned original."""
    key, _ = _keyfile(tmp_path)
    mf = _manifest_file(creator, tmp_path, _artifact(tmp_path))
    before = mf.read_bytes()

    def boom(_fd):
        raise OSError("ENOSPC")

    orig_fsync = signer.os.fsync
    signer.os.fsync = boom
    try:
        rc = signer.main([str(mf), "--key-file", str(key)])
    finally:
        signer.os.fsync = orig_fsync
    assert rc == 2
    assert mf.read_bytes() == before


def test_schema_problems_fail_verifier(signer, verifier, creator, tmp_path, capsys):
    """A structurally invalid manifest fails schema-check even when signed."""
    key, addr = _keyfile(tmp_path)
    mf = _manifest_file(creator, tmp_path, _artifact(tmp_path))
    signer.main([str(mf), "--key-file", str(key)])
    m = json.loads(mf.read_text())
    m["tree"]["expected"] = "zz"  # break hex shape after signing
    mf.write_text(json.dumps(m, indent=2, sort_keys=True))
    rc = verifier.main([str(mf), "--trusted-address", addr])
    out = capsys.readouterr().out
    assert rc == 1 and "schema-check FAIL" in out


def test_commit_binding_fail(signer, verifier, creator, tmp_path, capsys):
    key, addr = _keyfile(tmp_path)
    mf = _manifest_file(creator, tmp_path, _artifact(tmp_path))
    signer.main([str(mf), "--key-file", str(key)])
    capsys.readouterr()
    rc = verifier.main([str(mf), "--trusted-address", addr, "--commit", OTHER_COMMIT])
    out = capsys.readouterr().out
    assert rc == 1 and "binding-check FAIL" in out


def test_target_binding_fail(signer, verifier, creator, tmp_path, capsys):
    key, addr = _keyfile(tmp_path)
    mf = _manifest_file(creator, tmp_path, _artifact(tmp_path))
    signer.main([str(mf), "--key-file", str(key)])
    capsys.readouterr()
    rc = verifier.main([str(mf), "--trusted-address", addr, "--target", "fleet"])
    out = capsys.readouterr().out
    assert rc == 1 and "binding-check FAIL" in out


def test_host_binding_fail_and_unscoped_note(signer, verifier, creator, tmp_path, capsys):
    key, addr = _keyfile(tmp_path)
    mf = _manifest_file(creator, tmp_path, _artifact(tmp_path))
    signer.main([str(mf), "--key-file", str(key)])
    capsys.readouterr()
    rc = verifier.main([str(mf), "--trusted-address", addr, "--host", "other-host"])
    out = capsys.readouterr().out
    assert rc == 1 and "binding-check FAIL" in out

    # unscoped manifest (no target.hosts) passes --host with a NOTE —
    # strip hosts on the unsigned file, then sign
    mf2 = _manifest_file(creator, tmp_path, _artifact(tmp_path, "b.tar.gz", b"x"), name="m2.json")
    m2 = json.loads(mf2.read_text())
    m2["target"]["hosts"] = []
    mf2.write_text(json.dumps(m2, indent=2, sort_keys=True))
    assert signer.main([str(mf2), "--key-file", str(key)]) == 0
    rc = verifier.main([str(mf2), "--trusted-address", addr, "--host", "anything"])
    out = capsys.readouterr().out
    assert rc == 0 and "NOTE" in out and "unscoped" in out


def test_git_commit_manifest_roundtrip(signer, verifier, creator, tmp_path, capsys):
    key, addr = _keyfile(tmp_path)
    mf = _manifest_file(creator, tmp_path, None, mode="git-commit")
    assert signer.main([str(mf), "--key-file", str(key)]) == 0
    rc = verifier.main([str(mf), "--trusted-address", addr, "--commit", COMMIT])
    out = capsys.readouterr().out
    assert rc == 0 and out.strip().endswith("OK")
