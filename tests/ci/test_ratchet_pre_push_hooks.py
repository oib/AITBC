"""Pre-push ratchet hooks must stay wired (#1517, #4271)."""

from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]


def _pre_commit_text() -> str:
    path = REPO_ROOT / ".pre-commit-config.yaml"
    if not path.is_file():
        import pytest

        pytest.skip("thin archive: .pre-commit-config.yaml not present")
    return path.read_text()


def test_ratchet_hooks_on_pre_push():
    text = _pre_commit_text()
    for hook_id, script in (
        ("c901-ratchet", "check-c901-ratchet.sh"),
        ("except-ratchet", "check-except-ratchet.sh"),
        ("module-size-ratchet", "check-module-size.py"),
        ("critical-path-tests", "check-critical-path-tests.sh"),
    ):
        assert f"id: {hook_id}" in text
        assert script in text


def test_bandit_hook_runs_the_warning_asserting_script():
    """#4271: the pre-push bandit hook must be check-bandit.sh, not raw
    bandit — the script's zero-WARNING assertion is the whole point, and
    raw bandit exits 0 on malformed `# nosec` comments."""
    import yaml

    config = yaml.safe_load(_pre_commit_text())
    bandit_hooks = [hook for repo in config["repos"] for hook in repo.get("hooks", []) if hook.get("id") == "bandit"]
    assert len(bandit_hooks) == 1, f"expected exactly one bandit hook, got {bandit_hooks}"
    hook = bandit_hooks[0]
    assert hook["entry"] == "bash scripts/ci/check-bandit.sh"
    assert hook["stages"] == ["pre-push"]
    # #4630: the hook must NOT be always_run/pass_filenames:false — the
    # repo-wide `-r .` scan cost ~60s of silence per push and read as a hang.
    # The script scopes to the push's changed files instead (bandit findings
    # are per-file, so nothing is hidden) and still falls back to a full scan
    # on no args or a pyproject.toml change.
    assert hook.get("always_run") is not True
    assert hook.get("pass_filenames") is not False
    assert "\\.py$" in hook.get("files", "")


def test_bandit_script_keeps_full_scan_fallback():
    """#4630: check-bandit.sh must retain the no-args `-r .` path — `make
    bandit` / `make ci` call it without filenames and still need the whole
    tree scanned, and a pyproject.toml arg must force that same full scan
    because the config can change the gate itself."""
    script = (REPO_ROOT / "scripts/ci/check-bandit.sh").read_text()
    assert "scan_args=(-r .)" in script
    assert 'os.path.basename(a) == "pyproject.toml"' in script
