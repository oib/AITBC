"""#4711 DEPLOY-MANIFEST-SIGN-1 pins for update.sh's deploy-manifest gate.

update.sh --deploy-manifest / AITBC_DEPLOY_MANIFEST verifies a signed
aitbc-deploy-manifest/v1 against FETCH_HEAD before merge:
AITBC_DEPLOY_MANIFEST_MODE=off|warn|require (default warn). Tests drive the
real update.sh do_git_pull against scratch git repos, with the verifier
copied into the checkout (it is already-deployed trusted code on a real
node) and throwaway signing keys — nothing touches real remotes or /etc.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

eth_account = pytest.importorskip("eth_account")
from eth_account import Account  # noqa: E402

REPO = Path(__file__).resolve().parents[2]
UPDATE_SH = REPO / "scripts" / "deployment" / "update.sh"
VERIFY_SH = REPO / "scripts" / "deployment" / "verify-deploy-manifest.py"
CREATE = REPO / "scripts" / "deployment" / "deploy-manifest.py"
SIGN = REPO / "scripts" / "deployment" / "sign-deploy-manifest.py"

GIT_ENV = {
    **os.environ,
    "GIT_AUTHOR_NAME": "t",
    "GIT_AUTHOR_EMAIL": "t@t",
    "GIT_COMMITTER_NAME": "t",
    "GIT_COMMITTER_EMAIL": "t@t",
}


def _git(args: list[str], cwd: Path) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, env=GIT_ENV)


def _checkout_with_upstream(tmp_path: Path) -> tuple[Path, Path]:
    upstream = tmp_path / "upstream"
    upstream.mkdir()
    _git(["init", "-b", "main"], upstream)
    (upstream / "a.txt").write_text("a1\n")
    _git(["add", "-A"], upstream)
    _git(["commit", "-m", "base"], upstream)

    checkout = tmp_path / "repo"
    _git(["clone", "-b", "main", str(upstream), str(checkout)], tmp_path)
    return upstream, checkout


def _advance(upstream: Path) -> str:
    (upstream / "b.txt").write_text("new\n")
    _git(["add", "-A"], upstream)
    _git(["commit", "-m", "advance"], upstream)
    return _git(["rev-parse", "HEAD"], upstream).stdout.strip()


def _stage_node(checkout: Path) -> None:
    """Simulate the already-deployed trusted code a real node carries:
    the verifier in the tree and a venv python with eth_account."""
    dest = checkout / "scripts" / "deployment"
    dest.mkdir(parents=True, exist_ok=True)
    shutil.copy(VERIFY_SH, dest / "verify-deploy-manifest.py")
    venv_bin = checkout / "venv" / "bin"
    venv_bin.mkdir(parents=True, exist_ok=True)
    # NOT a symlink: CPython resolves symlink chains fully, so
    # venv/bin/python -> venv-python -> /usr/bin/python3 loses pyvenv.cfg
    # and runs as system python (no eth_account). A wrapper execs the real
    # interpreter by its venv path, preserving the venv context.
    wrapper = venv_bin / "python"
    wrapper.write_text(f'#!/bin/sh\nexec {sys.executable} "$@"\n')
    wrapper.chmod(0o755)


def _manifest(tmp_path: Path, commit: str, sign: bool = True) -> tuple[Path, str | None]:
    """Build (and optionally sign) a git-commit deploy manifest."""
    out = tmp_path / "deploy-manifest.json"
    proc = subprocess.run(
        [
            sys.executable,
            str(CREATE),
            "--repository",
            "oib/aitbc",
            "--commit",
            commit,
            "--deploy-mode",
            "git-commit",
            "--target-scope",
            "fleet",
            "--tree-expected",
            "b" * 64,
            "--out",
            str(out),
        ],
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    if not sign:
        return out, None
    acct = Account.create()
    key = tmp_path / "k.hex"
    hexkey = acct.key.hex()
    key.write_text((hexkey[2:] if hexkey.startswith("0x") else hexkey) + "\n")
    key.chmod(0o600)
    proc = subprocess.run(
        [sys.executable, str(SIGN), str(out), "--key-file", str(key)],
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    return out, acct.address


def _do_git_pull(checkout: Path, env_extra: dict | None = None) -> subprocess.CompletedProcess:
    script = f"""
        source {UPDATE_SH}
        AITBC_ROOT={checkout}
        VENV_DIR={checkout}/venv
        GIT_REMOTE={checkout}/../upstream
        NO_CHANGES=false
        detect_gpu() {{ :; }}
        do_git_pull
    """
    return subprocess.run(
        ["bash", "-c", script],
        capture_output=True,
        text=True,
        env={**GIT_ENV, **(env_extra or {})},
    )


def _head(checkout: Path) -> str:
    return _git(["rev-parse", "HEAD"], checkout).stdout.strip()


def test_gate_inert_without_manifest(tmp_path):
    upstream, checkout = _checkout_with_upstream(tmp_path)
    new_sha = _advance(upstream)
    _stage_node(checkout)
    before = _head(checkout)

    result = _do_git_pull(checkout)
    assert result.returncode == 0, result.stdout + result.stderr
    assert _head(checkout) == new_sha != before
    assert "deploy manifest" not in result.stdout + result.stderr


def test_gate_warn_bad_manifest_continues(tmp_path):
    upstream, checkout = _checkout_with_upstream(tmp_path)
    new_sha = _advance(upstream)
    _stage_node(checkout)
    bad = tmp_path / "bad.json"
    bad.write_text('{"format": "aitbc-deploy-manifest/v1"}')  # unsigned, schema-broken

    result = _do_git_pull(
        checkout,
        env_extra={
            "AITBC_DEPLOY_MANIFEST": str(bad),
            "AITBC_DEPLOY_MANIFEST_MODE": "warn",
        },
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert _head(checkout) == new_sha
    assert "deploy manifest verification failed" in result.stderr


def test_gate_require_bad_manifest_aborts_before_merge(tmp_path):
    upstream, checkout = _checkout_with_upstream(tmp_path)
    _advance(upstream)
    _stage_node(checkout)
    bad = tmp_path / "bad.json"
    bad.write_text("{}")
    before = _head(checkout)

    result = _do_git_pull(
        checkout,
        env_extra={
            "AITBC_DEPLOY_MANIFEST": str(bad),
            "AITBC_DEPLOY_MANIFEST_MODE": "require",
        },
    )
    assert result.returncode != 0
    assert "deploy manifest verification failed" in result.stderr
    assert _head(checkout) == before


def test_gate_require_signed_manifest_passes(tmp_path):
    upstream, checkout = _checkout_with_upstream(tmp_path)
    new_sha = _advance(upstream)
    _stage_node(checkout)
    manifest, signer_addr = _manifest(tmp_path, new_sha)
    before = _head(checkout)

    result = _do_git_pull(
        checkout,
        env_extra={
            "AITBC_DEPLOY_MANIFEST": str(manifest),
            "AITBC_DEPLOY_MANIFEST_MODE": "require",
            "AITBC_DEPLOY_MANIFEST_SIGNER": signer_addr,
        },
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert _head(checkout) == new_sha != before
    assert "deploy manifest verified" in result.stdout


def test_gate_require_manifest_for_wrong_commit_aborts(tmp_path):
    upstream, checkout = _checkout_with_upstream(tmp_path)
    _advance(upstream)
    _stage_node(checkout)
    manifest, signer_addr = _manifest(tmp_path, "d" * 40)  # not the incoming sha
    before = _head(checkout)

    result = _do_git_pull(
        checkout,
        env_extra={
            "AITBC_DEPLOY_MANIFEST": str(manifest),
            "AITBC_DEPLOY_MANIFEST_MODE": "require",
            "AITBC_DEPLOY_MANIFEST_SIGNER": signer_addr,
        },
    )
    assert result.returncode != 0
    assert "binding-check FAIL" in result.stdout  # verifier detail goes to stdout
    assert "deploy manifest verification failed" in result.stderr
    assert _head(checkout) == before


def test_gate_mode_off_skips_verification(tmp_path):
    upstream, checkout = _checkout_with_upstream(tmp_path)
    new_sha = _advance(upstream)
    _stage_node(checkout)
    bad = tmp_path / "bad.json"
    bad.write_text("{}")

    result = _do_git_pull(
        checkout,
        env_extra={
            "AITBC_DEPLOY_MANIFEST": str(bad),
            "AITBC_DEPLOY_MANIFEST_MODE": "off",
        },
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert _head(checkout) == new_sha


def test_gate_invalid_mode_treated_as_warn(tmp_path):
    upstream, checkout = _checkout_with_upstream(tmp_path)
    new_sha = _advance(upstream)
    _stage_node(checkout)
    bad = tmp_path / "bad.json"
    bad.write_text("{}")

    result = _do_git_pull(
        checkout,
        env_extra={
            "AITBC_DEPLOY_MANIFEST": str(bad),
            "AITBC_DEPLOY_MANIFEST_MODE": "bogus",
        },
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert _head(checkout) == new_sha
    assert "treating as warn" in result.stderr
