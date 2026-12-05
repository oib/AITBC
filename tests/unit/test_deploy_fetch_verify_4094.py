"""#4094 DEPLOY-FETCH-UNSIGNED-HTTP-1 pins.

The deploy path must refuse plaintext-http git remotes (unless
AITBC_ALLOW_INSECURE_HTTP=1) and verify incoming commit signatures before
merge — warn by default (AITBC_UPDATE_SIGVERIFY=warn), fail closed under
=required. Tests drive the real guard script and update.sh's do_git_pull
against scratch git repos; nothing touches real remotes or /etc.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
GUARD_SH = REPO / "scripts" / "deployment" / "git-update-guard.sh"
UPDATE_SH = REPO / "scripts" / "deployment" / "update.sh"

GIT_ENV = {
    **os.environ,
    "GIT_AUTHOR_NAME": "t",
    "GIT_AUTHOR_EMAIL": "t@t",
    "GIT_COMMITTER_NAME": "t",
    "GIT_COMMITTER_EMAIL": "t@t",
}


def _git(args: list[str], cwd: Path) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, env=GIT_ENV)


def _guard(script: str, env: dict | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["bash", "-c", f"source {GUARD_SH}\n{script}"],
        capture_output=True,
        text=True,
        env={**GIT_ENV, **(env or {})},
    )


def _checkout_with_upstream(tmp_path: Path) -> tuple[Path, Path]:
    """upstream repo + clone; returns (upstream, checkout)."""
    upstream = tmp_path / "upstream"
    upstream.mkdir()
    _git(["init", "-b", "main"], upstream)
    (upstream / "a.txt").write_text("a1\n")
    _git(["add", "-A"], upstream)
    _git(["commit", "-m", "base"], upstream)

    checkout = tmp_path / "repo"
    _git(["clone", "-b", "main", str(upstream), str(checkout)], tmp_path)
    return upstream, checkout


def _advance(upstream: Path, name: str = "b.txt") -> None:
    (upstream / name).write_text("new\n")
    _git(["add", "-A"], upstream)
    _git(["commit", "-m", "advance"], upstream)


# --- transport guard -------------------------------------------------------


def test_transport_allows_https_ssh_and_local_paths():
    for url in (
        "https://gitea.bubuit.net/oib/aitbc.git",
        "https://github.com/oib/AITBC.git",
        "git@gitea.bubuit.net:oib/aitbc.git",
        "ssh://git@gitea.bubuit.net/oib/aitbc.git",
        "/srv/git/repo.git",
        "../relative/repo.git",
    ):
        result = _guard(f"aitbc_git_check_transport '{url}' 'test remote'")
        assert result.returncode == 0, f"{url} refused: {result.stderr}"


def test_transport_refuses_http_unless_overridden():
    result = _guard("aitbc_git_check_transport 'http://gitea.bubuit.net:3000/oib/aitbc.git' 'test remote'")
    assert result.returncode != 0
    assert "plaintext-http" in result.stderr

    result = _guard(
        "aitbc_git_check_transport 'http://gitea.bubuit.net:3000/oib/aitbc.git' 'test remote'",
        env={"AITBC_ALLOW_INSECURE_HTTP": "1"},
    )
    assert result.returncode == 0, result.stderr


# --- signature verification -------------------------------------------------


def test_verify_unsigned_head_warn_passes_require_fails(tmp_path):
    _, checkout = _checkout_with_upstream(tmp_path)
    head = _git(["rev-parse", "HEAD"], checkout).stdout.strip()

    warn = _guard(f"aitbc_git_verify_head '{checkout}' '{head}' 'test'", env={"AITBC_UPDATE_SIGVERIFY": "warn"})
    assert warn.returncode == 0, warn.stderr
    assert "unsigned" in warn.stderr

    req = _guard(f"aitbc_git_verify_head '{checkout}' '{head}' 'test'", env={"AITBC_UPDATE_SIGVERIFY": "require"})
    assert req.returncode != 0

    off = _guard(f"aitbc_git_verify_head '{checkout}' '{head}' 'test'", env={"AITBC_UPDATE_SIGVERIFY": "off"})
    assert off.returncode == 0
    assert off.stderr == ""


def test_verify_range_covers_only_incoming_commits(tmp_path):
    upstream, checkout = _checkout_with_upstream(tmp_path)
    _advance(upstream)
    _git(["fetch", "origin", "main"], checkout)
    old = _git(["rev-parse", "HEAD"], checkout).stdout.strip()
    new = _git(["rev-parse", "origin/main"], checkout).stdout.strip()

    # warn mode: one unsigned incoming commit → warning, still passes.
    res = _guard(
        f"aitbc_git_verify_range '{checkout}' '{old}' '{new}' 'range test'",
        env={"AITBC_UPDATE_SIGVERIFY": "warn"},
    )
    assert res.returncode == 0, res.stderr
    assert "1 unsigned" in res.stderr

    res = _guard(
        f"aitbc_git_verify_range '{checkout}' '{old}' '{new}' 'range test'",
        env={"AITBC_UPDATE_SIGVERIFY": "require"},
    )
    assert res.returncode != 0


def test_verify_accepts_ssh_signed_commit_with_allowed_signers(tmp_path):
    """A commit signed with an ssh key trusted via allowed_signers verifies."""
    keydir = tmp_path / "keys"
    keydir.mkdir()
    key = keydir / "signer"
    subprocess.run(["ssh-keygen", "-t", "ed25519", "-N", "", "-f", str(key)], check=True, capture_output=True)
    pubkey = Path(str(key) + ".pub").read_text().split()[:2]
    pubkey[0] = "ssh-ed25519"
    signers = tmp_path / "allowed_signers"
    signers.write_text(f"* {' '.join(pubkey)}\n")

    upstream, checkout = _checkout_with_upstream(tmp_path)
    # Re-sign history: amend base commit with ssh signature.
    env = {
        **GIT_ENV,
        "GIT_CONFIG_COUNT": "4",
        "GIT_CONFIG_KEY_0": "gpg.format",
        "GIT_CONFIG_VALUE_0": "ssh",
        "GIT_CONFIG_KEY_1": "user.signingkey",
        "GIT_CONFIG_VALUE_1": str(key),
        "GIT_CONFIG_KEY_2": "commit.gpgsign",
        "GIT_CONFIG_VALUE_2": "true",
        "GIT_CONFIG_KEY_3": "gpg.ssh.allowedSignersFile",
        "GIT_CONFIG_VALUE_3": str(signers),
    }
    subprocess.run(["git", "commit", "--amend", "--no-edit", "-S"], cwd=upstream, env=env, check=True, capture_output=True)
    head = _git(["rev-parse", "HEAD"], upstream).stdout.strip()
    # fetch the signed head into the checkout's object store
    _git(["fetch", str(upstream), "main"], checkout)

    res = _guard(
        f"aitbc_git_verify_head '{checkout}' '{head}' 'signed test'",
        env={"AITBC_UPDATE_SIGVERIFY": "require", "AITBC_ALLOWED_SIGNERS": str(signers)},
    )
    assert res.returncode == 0, res.stderr


# --- update.sh do_git_pull integration --------------------------------------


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


def test_do_git_pull_unsigned_commits_warn_and_merge(tmp_path):
    upstream, checkout = _checkout_with_upstream(tmp_path)
    _advance(upstream, "b.txt")

    result = _do_git_pull(checkout, env_extra={"AITBC_UPDATE_SIGVERIFY": "warn"})
    assert result.returncode == 0, result.stdout + result.stderr
    assert (checkout / "b.txt").exists()
    assert "unsigned" in result.stderr


def test_do_git_pull_require_mode_aborts_before_merge(tmp_path):
    upstream, checkout = _checkout_with_upstream(tmp_path)
    _advance(upstream, "b.txt")
    before = _git(["rev-parse", "HEAD"], checkout).stdout.strip()

    result = _do_git_pull(checkout, env_extra={"AITBC_UPDATE_SIGVERIFY": "require"})
    assert result.returncode != 0
    assert "signature verification" in result.stderr
    # Merge never happened — HEAD and tree unchanged.
    assert _git(["rev-parse", "HEAD"], checkout).stdout.strip() == before
    assert not (checkout / "b.txt").exists()


def test_do_git_pull_local_path_remote_not_blocked_by_transport(tmp_path):
    """File-path remotes (the fleet's bundle/local flows) are not http URLs."""
    upstream, checkout = _checkout_with_upstream(tmp_path)
    _advance(upstream, "b.txt")
    result = _do_git_pull(checkout)
    assert result.returncode == 0, result.stdout + result.stderr
