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
    assert hook["pass_filenames"] is False
