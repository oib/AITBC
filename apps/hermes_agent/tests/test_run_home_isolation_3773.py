"""Pin for AUDIT-HE-SHARED-HOME-MEMORY-CROSSES-BUYERS-1 (#3773).

Every paid /run shared the service HERMES_HOME, so hermes loaded
MEMORY.md/USER.md into each run's system prompt — one buyer's memories
reached every later buyer, and all transcripts accumulated in one
state.db.

Desired behaviour: each run gets its own throwaway HERMES_HOME carrying
only shop-controlled config (config.yaml/auth.json/.env/SOUL.md copied,
skills/ linked); memories/, sessions/, state.db are never shared.
These FAIL on unfixed main, where the child inherits the service
HERMES_HOME verbatim.
"""

import importlib.util
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

_spec = importlib.util.spec_from_file_location("aitbc_hermes_main_runhome", Path(__file__).resolve().parents[1] / "main.py")
hermes = importlib.util.module_from_spec(_spec)
assert _spec.loader is not None
sys.modules["aitbc_hermes_main_runhome"] = hermes
_spec.loader.exec_module(hermes)


def _service_home(tmp_path: Path) -> Path:
    """A stand-in service HERMES_HOME with config and buyer-state dirs."""
    home = tmp_path / "service_home"
    (home / "memories").mkdir(parents=True)
    (home / "sessions").mkdir()
    (home / "skills" / "demo").mkdir(parents=True)
    (home / "config.yaml").write_text("model:\n  default: shop-model\n")
    (home / "auth.json").write_text('{"token": "shop"}')
    (home / ".env").write_text("OPENROUTER_API_KEY=x\n")
    (home / "SOUL.md").write_text("shop persona\n")
    (home / "skills" / "demo" / "SKILL.md").write_text("# demo\n")
    (home / "memories" / "MEMORY.md").write_text("buyer A secret\n")
    (home / "state.db").write_bytes(b"sqlite")
    return home


def _recording_hermes(tmp_path: Path) -> Path:
    """Fake hermes that reports the HERMES_HOME it actually saw."""
    out = tmp_path / "seen.json"
    fake = tmp_path / "fake-hermes"
    fake.write_text(
        "#!/bin/sh\n"
        f'printf \'{{"home": "%s", "has_config": %s, "has_memories": %s}}\' '
        '"$HERMES_HOME" '
        '"$(test -f "$HERMES_HOME/config.yaml" && echo true || echo false)" '
        '"$(test -e "$HERMES_HOME/memories" && echo true || echo false)" '
        f'> "{out}"\n'
        'echo "done"\n'
    )
    fake.chmod(0o755)
    return fake


def _patch(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    home = _service_home(tmp_path)
    seen = tmp_path / "seen.json"
    fake = _recording_hermes(tmp_path)
    monkeypatch.setattr(hermes, "_HERMES_HOME", str(home))
    monkeypatch.setattr(hermes, "_HERMES_PATH", str(fake))
    monkeypatch.setattr(hermes, "_HERMES_PYTHON", str(fake))
    monkeypatch.setattr(hermes, "_HERMES_DEFAULT_MODEL", "m")
    monkeypatch.setattr(hermes, "_HERMES_DEFAULT_PROVIDER", "p")
    monkeypatch.setattr(hermes, "_HERMES_DEFAULT_TOOLSETS", "core")
    monkeypatch.setattr(hermes, "_HERMES_ALLOWED_MODELS", [])
    monkeypatch.setattr(hermes, "_HERMES_ALLOWED_PROVIDERS", [])
    monkeypatch.setattr(hermes, "_HERMES_ALLOWED_TOOLSETS", [])
    monkeypatch.setattr(hermes, "report_request_billing", AsyncMock(return_value=True))
    return seen


def _raw(job_id: str) -> SimpleNamespace:
    return SimpleNamespace(headers={"X-Access-Key": "k", "X-Access-Secret": "s", "X-Job-Id": job_id})


@pytest.mark.asyncio
async def test_each_run_gets_isolated_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seen = _patch(monkeypatch, tmp_path)
    req = hermes.HermesRunRequest(prompt="x")
    service_home = str(tmp_path / "service_home")

    homes = []
    for job in ("job-a", "job-b"):
        resp = await hermes.run_hermes(req, _raw(job), {"job_id": job}, None)
        assert resp.status_code == 200
        seen_json = json.loads(seen.read_text())
        homes.append(seen_json)
        # Shop config must be present in the run home.
        assert seen_json["has_config"] is True
        # Buyer state must NOT be shared into the run home.
        assert seen_json["has_memories"] is False
        # And it must not be the service home itself — runs get a fresh
        # tempdir home (system temp, prefix hermes_run_).
        assert seen_json["home"] != service_home
        assert "hermes_run_" in seen_json["home"]

    # Two different paid runs never share a home.
    assert homes[0]["home"] != homes[1]["home"]
