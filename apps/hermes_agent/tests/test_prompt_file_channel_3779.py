"""Pins for HERMES-PROMPT-ARGV-1 (#3779).

The buyer's prompt must never appear in the spawned process's OS-level
argv — /proc/<pid>/cmdline is world-readable for the whole run. The prompt
travels via a 0600 file in the run tmpdir; ``hermes_prompt_file.py``
(launched under the hermes venv interpreter) injects it into the child's
own sys.argv, preserving identical hermes CLI semantics.
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import stat
import sys
import types
from pathlib import Path

import pytest

# Same unique-module-name convention as the sibling suites.
_APP_DIR = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("aitbc_hermes_main_3779", _APP_DIR / "main.py")
hermes = importlib.util.module_from_spec(_spec)
assert _spec.loader is not None
sys.modules["aitbc_hermes_main_3779"] = hermes
_spec.loader.exec_module(hermes)

HermesRunRequest = hermes.HermesRunRequest

_LAUNCHER_SPEC = importlib.util.spec_from_file_location("aitbc_hermes_prompt_file_3779", _APP_DIR / "hermes_prompt_file.py")
launcher = importlib.util.module_from_spec(_LAUNCHER_SPEC)
assert _LAUNCHER_SPEC.loader is not None
sys.modules["aitbc_hermes_prompt_file_3779"] = launcher
_LAUNCHER_SPEC.loader.exec_module(launcher)


def _patch_run_env(monkeypatch: pytest.MonkeyPatch, fake: Path) -> None:
    monkeypatch.setattr(hermes, "_HERMES_PATH", str(fake))
    monkeypatch.setattr(hermes, "_HERMES_PYTHON", str(fake))
    monkeypatch.setattr(hermes, "_HERMES_DEFAULT_MODEL", "test-model")
    monkeypatch.setattr(hermes, "_HERMES_DEFAULT_PROVIDER", "test-provider")
    monkeypatch.setattr(hermes, "_HERMES_DEFAULT_TOOLSETS", "core")
    monkeypatch.setattr(hermes, "_HERMES_ALLOWED_MODELS", [])
    monkeypatch.setattr(hermes, "_HERMES_ALLOWED_PROVIDERS", [])
    monkeypatch.setattr(hermes, "_HERMES_ALLOWED_TOOLSETS", [])


def test_prompt_file_is_0600_with_exact_content(tmp_path: Path) -> None:
    """The file channel is only private if the mode is 0600 and bytes round-trip."""
    prompt = "buyer prompt with unicode: €\nsecond line"
    path = hermes._write_prompt_file(str(tmp_path), prompt)
    assert path.endswith("hermes_prompt.txt")
    assert Path(path).read_text(encoding="utf-8") == prompt
    mode = stat.S_IMODE(os.stat(path).st_mode)
    assert mode == 0o600, f"prompt file mode {oct(mode)} — must be owner-only"


def test_prompt_file_refuses_overwrite(tmp_path: Path) -> None:
    """O_EXCL: a stale file in the run dir is never silently reused."""
    hermes._write_prompt_file(str(tmp_path), "first")
    with pytest.raises(FileExistsError):
        hermes._write_prompt_file(str(tmp_path), "second")


def test_launcher_rebuilds_hermes_argv(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """The launcher reads argv[1] as the prompt file and hands
    ``['hermes', '-z', <prompt>, *rest]`` to hermes_cli.main.main."""
    prompt_file = tmp_path / "prompt.txt"
    prompt_file.write_text("the buyer prompt", encoding="utf-8")

    seen: dict[str, object] = {}

    def fake_hermes_main() -> int:
        seen["argv"] = list(sys.argv)
        return 0

    fake_main_mod = types.ModuleType("hermes_cli.main")
    fake_main_mod.main = fake_hermes_main  # type: ignore[attr-defined]
    fake_pkg = types.ModuleType("hermes_cli")
    monkeypatch.setitem(sys.modules, "hermes_cli", fake_pkg)
    monkeypatch.setitem(sys.modules, "hermes_cli.main", fake_main_mod)
    monkeypatch.setattr(sys, "argv", ["hermes_prompt_file.py", str(prompt_file), "--usage-file", "/tmp/u", "--model", "m"])

    assert launcher.main() == 0
    assert seen["argv"] == ["hermes", "-z", "the buyer prompt", "--usage-file", "/tmp/u", "--model", "m"]


def test_launcher_requires_prompt_file_arg() -> None:
    assert launcher.main.__doc__ is not None  # sanity: module loaded
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(sys, "argv", ["hermes_prompt_file.py"])
        assert launcher.main() == 2


def test_discover_python_prefers_probe_passing_candidate(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Candidates are skipped unless they can actually import hermes_cli —
    a sibling system python next to a wrapper script must not be picked."""
    good = tmp_path / "good-python"
    good.write_text("#!/bin/sh\nexit 0\n")
    good.chmod(0o755)
    bad = tmp_path / "bad-python"
    bad.write_text("#!/bin/sh\nexit 1\n")
    bad.chmod(0o755)

    async def fake_probe(candidate: str) -> bool:
        return candidate == str(good)

    monkeypatch.setattr(hermes, "_hermes_python_candidates", lambda: [str(bad), str(good)])
    monkeypatch.setattr(hermes, "_probe_hermes_python", fake_probe)
    assert asyncio.run(hermes._discover_python()) == str(good)


def test_discover_python_returns_none_when_all_fail(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    bad = tmp_path / "bad-python"
    bad.write_text("#!/bin/sh\nexit 1\n")
    bad.chmod(0o755)

    async def fake_probe(candidate: str) -> bool:
        return False

    monkeypatch.setattr(hermes, "_hermes_python_candidates", lambda: [str(bad)])
    monkeypatch.setattr(hermes, "_probe_hermes_python", fake_probe)
    assert asyncio.run(hermes._discover_python()) is None


@pytest.mark.asyncio
async def test_end_to_end_prompt_via_file_not_argv(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Full /run path with a fake interpreter: the prompt reaches the
    'result' (our fake cats the prompt file) while the child's own
    /proc cmdline contains only paths — the leak channel is closed."""
    prompt = "SECRET-BUYER-PROMPT-3779 do not leak"
    cmdline_dump = tmp_path / "cmdline.txt"
    fake = tmp_path / "fake-python"
    # argv to the fake: $1=launcher path, $2=prompt file, rest=hermes args.
    # Record our own cmdline, then echo the prompt file as the run output.
    fake.write_text(f'#!/bin/sh\ntr "\\0" " " < /proc/$$/cmdline > {cmdline_dump}\ncat "$2"\n')
    fake.chmod(0o755)
    _patch_run_env(monkeypatch, fake)

    resp = await hermes._run_hermes_inner(HermesRunRequest(prompt=prompt, max_time=30))
    assert resp.status_code == 200
    body = json.loads(resp.body)
    assert body["text"] == prompt

    recorded = cmdline_dump.read_text()
    assert prompt not in recorded, f"prompt leaked into child cmdline: {recorded}"
    assert "hermes_prompt_file.py" in recorded
    assert "hermes_prompt.txt" in recorded
