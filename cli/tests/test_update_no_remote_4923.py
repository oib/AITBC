"""#4923 PLAYER-G3-UPDATE-CHECK-NO-REMOTE-1: `update --check` on a checkout
with no git remotes must say so plainly.

S21 on the sandbox mesh: ``git remote -v`` is empty and ``aitbc update
--check`` exited 3 with "Unknown git remote 'origin' (configured: none);
pass a remote name, not a URL" — a message written for the #2881
URL-injection case, mentioning a URL the caller never passed.
"""

import subprocess

from click.testing import CliRunner

import aitbc_cli.commands.update as up


def _invoke_with_remotes(monkeypatch, tmp_path, remote_stdout, args=None):
    def fake_run(cmd, **kwargs):
        out = remote_stdout if cmd[:2] == ["git", "remote"] else ""
        return subprocess.CompletedProcess(cmd, 0, out, "")

    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setattr(up, "_short_sha", lambda *a, **kw: "abc1234")
    monkeypatch.setattr(up, "_ahead_behind", lambda *a, **kw: (0, 0))
    monkeypatch.setattr(up, "REPO_ROOT", tmp_path)
    (tmp_path / ".git").mkdir()
    return CliRunner().invoke(up.update, args or ["--check"], obj={"output_format": "plain"})


def test_no_remotes_says_plainly_why_not(monkeypatch, tmp_path):
    result = _invoke_with_remotes(monkeypatch, tmp_path, "")
    assert result.exit_code != 0
    assert "no git remotes configured" in result.output
    assert "git remote add origin" in result.output
    # the #2881 URL-injection tail must not appear — nobody passed a URL
    assert "not a URL" not in result.output


def test_unknown_remote_keeps_url_guard_message(monkeypatch, tmp_path):
    result = _invoke_with_remotes(monkeypatch, tmp_path, "origin\n", args=["--remote", "upstream", "--check"])
    assert result.exit_code != 0
    assert "Unknown git remote 'upstream'" in result.output
    assert "not a URL" in result.output
