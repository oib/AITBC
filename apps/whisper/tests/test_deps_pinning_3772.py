"""Pins for AUDIT-WH-DEPS-UNPINNED-NOW-DEPLOYED-1 (#3772).

Whisper's deps were pip-installed ad-hoc and sat in no lock file, and the
HF model was fetched with no revision pin. Pinned here: the six deps are
optional pyproject entries covered by the ``whisper`` extra, the profile
installer adds that extra only when the node runs aitbc-whisper, and the
model load passes a pinned revision.
"""

from __future__ import annotations

import importlib.util
import tomllib
import uuid
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[3]
_APP_DIR = Path(__file__).resolve().parents[1]
_MAIN_PATH = _APP_DIR / "main.py"
_PYPROJECT = _REPO_ROOT / "pyproject.toml"
_INSTALL_PROFILES = _REPO_ROOT / "scripts/deployment/install-profiles.sh"

_WHISPER_DEPS = {
    "faster-whisper",
    "av",
    "ctranslate2",
    "onnxruntime",
    "tokenizers",
    "huggingface-hub",
}

# The snapshot commit deployed on node2 when this row was filed — the pin
# must keep tracking THAT revision, not silently drift to a newer one.
_DEPLOYED_BASE_REVISION = "ebe41f70d5b6dfa9166e2c581c45c9c0cfc57b66"


def _pyproject() -> dict:
    return tomllib.loads(_PYPROJECT.read_text())


def test_whisper_deps_are_optional_and_in_extra() -> None:
    data = _pyproject()
    deps = data["tool"]["poetry"]["dependencies"]
    for name in _WHISPER_DEPS:
        assert name in deps, f"{name} missing from pyproject dependencies"
        assert deps[name].get("optional") is True, f"{name} must be optional (whisper extra only)"
    extra = data["tool"]["poetry"]["extras"]["whisper"]
    assert set(extra) == _WHISPER_DEPS


def test_av_stays_below_v19() -> None:
    """faster-whisper 1.2.1 uses av.open kwargs PyAV 19 removed (#2319)."""
    constraint = _pyproject()["tool"]["poetry"]["dependencies"]["av"]["version"]
    assert "<19" in constraint or "< 19" in constraint


def test_install_profiles_adds_whisper_extra_when_service_present() -> None:
    """The whisper extra is conditional on the node actually running
    aitbc-whisper — env file or enabled unit — never unconditional."""
    src = _INSTALL_PROFILES.read_text()
    assert "aitbc-whisper.env" in src
    assert "is-enabled aitbc-whisper" in src
    assert 'EXTRAS="${EXTRAS}${EXTRAS:+ }whisper"' in src


def _load_main(monkeypatch: pytest.MonkeyPatch, env: dict[str, str]):
    # Clean baseline: a WHISPER_* var leaking in from the runner's env must
    # not decide the pin under test.
    for key in ("WHISPER_MODEL", "WHISPER_MODEL_REVISION", "WHISPER_DEVICE", "WHISPER_COMPUTE_TYPE"):
        monkeypatch.delenv(key, raising=False)
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    module_name = f"aitbc_whisper_main_{uuid.uuid4().hex[:8]}"
    spec = importlib.util.spec_from_file_location(module_name, _MAIN_PATH)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def test_model_revision_defaults_to_deployed_base_commit(monkeypatch: pytest.MonkeyPatch) -> None:
    mod = _load_main(monkeypatch, {"WHISPER_MODEL": "base"})
    assert mod._model_revision == _DEPLOYED_BASE_REVISION


def test_model_revision_env_override_wins(monkeypatch: pytest.MonkeyPatch) -> None:
    mod = _load_main(monkeypatch, {"WHISPER_MODEL": "base", "WHISPER_MODEL_REVISION": "abc123"})
    assert mod._model_revision == "abc123"


def test_nonbase_model_does_not_inherit_base_revision(monkeypatch: pytest.MonkeyPatch) -> None:
    """A different WHISPER_MODEL resolves to a different HF repo — the base
    commit would 404 there, so it must not be applied silently."""
    mod = _load_main(monkeypatch, {"WHISPER_MODEL": "small"})
    assert mod._model_revision is None


def test_whispermodel_receives_revision() -> None:
    """Source pin: the resolved revision reaches WhisperModel — an unpinned
    snapshot_download would track the repo's moving HEAD again."""
    src = _MAIN_PATH.read_text()
    assert "revision=_model_revision" in src
