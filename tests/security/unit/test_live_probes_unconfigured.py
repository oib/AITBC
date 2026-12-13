"""Pins for #4611 — the live-probe tier must not probe a placeholder host.

``AITBC_LIVE_BASE_URL`` used to default to ``https://hub.example.net``, so
every security-nightly run reported 9/9 SKIP against a name that never
resolves. Unset now means "tier unconfigured": exit 0 with an explicit
skip line, and only a configured target gets probed.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

_LIVE_DIR = Path(__file__).resolve().parents[1] / "live"
_spec = importlib.util.spec_from_file_location("aitbc_live_probes_4611", _LIVE_DIR / "probes.py")
probes = importlib.util.module_from_spec(_spec)
assert _spec.loader is not None
sys.modules["aitbc_live_probes_4611"] = probes
_spec.loader.exec_module(probes)


def _exec_probes_fresh(name: str) -> object:
    """Execute probes.py as a new module so import-time env reads re-run."""
    spec = importlib.util.spec_from_file_location(name, _LIVE_DIR / "probes.py")
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


def test_import_default_is_empty_when_env_absent(monkeypatch: pytest.MonkeyPatch) -> None:
    """Pin the default itself (#4611 pin-gap): with AITBC_LIVE_BASE_URL
    unset at import time the module must not fall back to a placeholder —
    a restored ``hub.example.net`` default fails here even though the
    control-flow pins above monkeypatch BASE_URL post-import."""
    monkeypatch.delenv("AITBC_LIVE_BASE_URL", raising=False)
    mod = _exec_probes_fresh("aitbc_live_probes_4611_noenv")
    assert mod.BASE_URL == ""


def test_import_default_uses_configured_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AITBC_LIVE_BASE_URL", "https://edge.example.net/")
    mod = _exec_probes_fresh("aitbc_live_probes_4611_env")
    assert mod.BASE_URL == "https://edge.example.net"


def test_unconfigured_target_skips_tier(capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(probes, "BASE_URL", "")
    assert probes.main() == 0
    out = capsys.readouterr().out
    assert "AITBC_LIVE_BASE_URL not set" in out
    assert "hub.example.net" not in out


def test_configured_but_unreachable_target_still_skips_gracefully(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A configured target that refuses connections keeps the old
    skip-graceful contract: unreachable is SKIP, never FAIL."""
    monkeypatch.setattr(probes, "BASE_URL", "http://127.0.0.1:1")
    monkeypatch.setattr(probes, "RATELIMIT_PROBE_ENABLED", False)
    assert probes.main() == 0
    out = capsys.readouterr().out
    assert "9 skip, 0 fail" in out
