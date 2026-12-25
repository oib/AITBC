"""#5303 — update.sh fleet rollout pin (AITBC_DEPLOY_SHA / --at)."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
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


def _checkout_with_upstream(tmp_path: Path) -> tuple[Path, Path]:
    upstream = tmp_path / "upstream"
    upstream.mkdir()
    _git(["init", "-b", "main"], upstream)
    (upstream / "a.txt").write_text("a1\n")
    _git(["add", "-A"], upstream)
    _git(["commit", "-m", "base"], upstream)
    pin_sha = _git(["rev-parse", "HEAD"], upstream).stdout.strip()

    (upstream / "b.txt").write_text("b\n")
    _git(["add", "-A"], upstream)
    _git(["commit", "-m", "advance"], upstream)
    tip_sha = _git(["rev-parse", "HEAD"], upstream).stdout.strip()

    checkout = tmp_path / "repo"
    _git(["clone", "-b", "main", str(upstream), str(checkout)], tmp_path)
    _git(["reset", "--hard", pin_sha], checkout)

    return upstream, checkout, pin_sha, tip_sha


def _stage_node(checkout: Path) -> None:
    venv = checkout / "venv"
    venv.mkdir()
    (venv / "bin").mkdir(parents=True)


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


def test_pin_merges_to_older_commit_while_fetch_head_is_newer(tmp_path):
    _upstream, checkout, pin_sha, tip_sha = _checkout_with_upstream(tmp_path)
    _stage_node(checkout)
    assert pin_sha != tip_sha

    result = _do_git_pull(checkout, env_extra={"AITBC_DEPLOY_SHA": pin_sha, "AITBC_UPDATE_SIGVERIFY": "off"})
    assert result.returncode == 0, result.stdout + result.stderr

    head = _git(["rev-parse", "HEAD"], checkout).stdout.strip()
    assert head == pin_sha
    assert "Fleet rollout pin active" in result.stdout


def test_unpinned_still_merges_to_tip(tmp_path):
    _upstream, checkout, pin_sha, tip_sha = _checkout_with_upstream(tmp_path)
    _stage_node(checkout)

    result = _do_git_pull(checkout, env_extra={"AITBC_UPDATE_SIGVERIFY": "off"})
    assert result.returncode == 0, result.stdout + result.stderr
    assert _git(["rev-parse", "HEAD"], checkout).stdout.strip() == tip_sha
    assert pin_sha != tip_sha


def test_pin_not_on_main_aborts(tmp_path):
    upstream = tmp_path / "upstream"
    upstream.mkdir()
    _git(["init", "-b", "main"], upstream)
    (upstream / "a.txt").write_text("a\n")
    _git(["add", "-A"], upstream)
    _git(["commit", "-m", "base"], upstream)
    base = _git(["rev-parse", "HEAD"], upstream).stdout.strip()

    _git(["checkout", "-b", "side"], upstream)
    (upstream / "side.txt").write_text("side\n")
    _git(["add", "-A"], upstream)
    _git(["commit", "-m", "side-only"], upstream)
    side = _git(["rev-parse", "HEAD"], upstream).stdout.strip()

    _git(["checkout", "main"], upstream)
    (upstream / "b.txt").write_text("b\n")
    _git(["add", "-A"], upstream)
    _git(["commit", "-m", "main-tip"], upstream)
    tip = _git(["rev-parse", "HEAD"], upstream).stdout.strip()
    assert side != tip

    checkout = tmp_path / "repo"
    _git(["clone", "-b", "main", str(upstream), str(checkout)], tmp_path)
    _git(["reset", "--hard", base], checkout)
    # side commit is not on main but must exist locally for rev-parse
    _git(["fetch", str(upstream), "side:refs/remotes/upstream/side"], checkout)
    _stage_node(checkout)

    result = _do_git_pull(checkout, env_extra={"AITBC_DEPLOY_SHA": side, "AITBC_UPDATE_SIGVERIFY": "off"})
    assert result.returncode != 0
    assert "not on fetched main" in result.stderr
    assert _git(["rev-parse", "HEAD"], checkout).stdout.strip() == base
