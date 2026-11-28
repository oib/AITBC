"""#3275 — package metadata must describe the code that ships.

The audit found packaging drift across ``packages/py`` and
``packages/aitbc-shared``:

- ``aitbc-agent-sdk`` carried a ``setup.py`` that ran ``find_packages()``
  against a ``src/`` layout (it found only ``tests``), imported ``tomli``
  unguarded, and declared console scripts and ``package_data`` for
  modules/directories that do not exist — while disagreeing with the
  authoritative ``pyproject.toml``;
- ``aitbc-sdk`` and ``aitbc-agent-sdk`` imported ``aitbc`` (the repo-root
  package), ``cryptography`` and ``httpx`` without declaring them, and
  declared ``requests``/``pydantic``/``pynacl`` they never import;
- ``aitbc-shared`` imported ``pydantic``, ``pydantic_settings`` and
  ``aitbc.constants`` undeclared (documented as a known layering defect
  in ``scripts/utils/install-path-packages.sh``);
- every package pinned ``requires-python ==3.13.5`` while the code is
  ordinary 3.13;
- ``aitbc_agent.__version__`` said ``1.0.0`` against a ``0.1.0``
  pyproject.

These pins parse each ``pyproject.toml`` with ``tomllib`` and assert the
metadata matches the real dependency surface, so a re-added ``setup.py``,
a phantom dep, or a re-tightened python pin fails here.
"""

from __future__ import annotations

import tomllib
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]

PYPROJECTS = {
    "aitbc-agent-sdk": REPO_ROOT / "packages/py/aitbc-agent-sdk/pyproject.toml",
    "aitbc-sdk": REPO_ROOT / "packages/py/aitbc-sdk/pyproject.toml",
    "aitbc-crypto": REPO_ROOT / "packages/py/aitbc-crypto/pyproject.toml",
    "aitbc-agent-core": REPO_ROOT / "packages/py/aitbc-agent-core/pyproject.toml",
    "aitbc-errors": REPO_ROOT / "packages/py/aitbc-errors/pyproject.toml",
    "aitbc-shared": REPO_ROOT / "packages/aitbc-shared/pyproject.toml",
}


def _load(name: str) -> dict:
    with PYPROJECTS[name].open("rb") as f:
        return tomllib.load(f)


def _dep_names(data: dict) -> set[str]:
    return {
        d.split(">")[0].split("=")[0].split("[")[0].strip().lower() for d in data.get("project", {}).get("dependencies", [])
    }


def test_agent_sdk_has_no_setup_py() -> None:
    """pyproject (src layout) is the single source of build metadata."""
    pkg_dir = PYPROJECTS["aitbc-agent-sdk"].parent
    assert not (pkg_dir / "setup.py").exists()
    assert not (pkg_dir / "setup.cfg").exists()


def test_requires_python_relaxed() -> None:
    """No package pins the exact interpreter patch version anymore."""
    for name, _path in PYPROJECTS.items():
        data = _load(name)
        req = data.get("project", {}).get("requires-python")
        if req is None:
            # poetry-style pyproject (aitbc-agent-core) keeps it under
            # [tool.poetry.dependencies] python = ...
            req = data.get("tool", {}).get("poetry", {}).get("dependencies", {}).get("python")
        assert req is not None, f"{name}: no python requirement declared"
        assert "==" not in req, f"{name}: requires-python still pinned: {req}"
        assert req in (">=3.13", ">=3.13,<4", ">=3.13.0"), f"{name}: unexpected requires-python {req}"


def test_agent_sdk_declares_real_deps() -> None:
    deps = _dep_names(_load("aitbc-agent-sdk"))
    # src imports: aitbc.* (repo root), cryptography (RSA identities),
    # httpx (compute_consumer/edge_api_client/swarm_coordinator).
    assert {"aitbc", "cryptography", "httpx"} <= deps
    # Declared but never imported by src: requests, pydantic.
    assert "requests" not in deps
    assert "pydantic" not in deps
    # Path dep so poetry can resolve the repo-root package.
    poetry_deps = _load("aitbc-agent-sdk")["tool"]["poetry"]["dependencies"]
    assert poetry_deps["aitbc"]["path"] == "../../.."
    # Path deps resolve relative to the package directory.
    target = (PYPROJECTS["aitbc-agent-sdk"].parent / poetry_deps["aitbc"]["path"]).resolve()
    assert (target / "pyproject.toml").exists()


def test_sdk_declares_real_deps() -> None:
    data = _load("aitbc-sdk")
    deps = _dep_names(data)
    # src imports: httpx (receipts), aitbc_crypto.signing,
    # aitbc_errors.*, aitbc.* (client/messaging/retry).
    assert {"httpx", "aitbc-crypto", "aitbc-errors", "aitbc"} <= deps
    # Declared but never imported by src: pydantic, pynacl (nacl arrives
    # transitively via aitbc-crypto).
    assert "pydantic" not in deps
    assert "pynacl" not in deps
    # Optional aitbc_cli integration is an extra, not a hard dep.
    optional = data["project"].get("optional-dependencies", {})
    assert any(d.startswith("aitbc-cli") for d in optional.get("cli", []))
    assert "aitbc-cli" not in deps


def test_shared_declares_real_deps() -> None:
    deps = _dep_names(_load("aitbc-shared"))
    # aitbc_shared/core/config.py imports pydantic + pydantic_settings and
    # aitbc.constants; orm/models use sqlmodel/sqlalchemy.
    assert {"sqlmodel", "sqlalchemy", "pydantic", "pydantic-settings", "aitbc"} <= deps


def test_agent_core_python_constraint() -> None:
    py = _load("aitbc-agent-core")["tool"]["poetry"]["dependencies"]["python"]
    assert "==" not in py
    assert py == ">=3.13"


def test_poetry_path_deps_resolve() -> None:
    """Every [tool.poetry.dependencies] path entry points at a real
    project directory, relative to the package that declares it."""
    for name, path in PYPROJECTS.items():
        data = _load(name)
        for dep, spec in data.get("tool", {}).get("poetry", {}).get("dependencies", {}).items():
            if not isinstance(spec, dict) or "path" not in spec:
                continue
            target = (path.parent / spec["path"]).resolve()
            assert (target / "pyproject.toml").exists() or (target / "setup.py").exists(), (
                f"{name}: path dep {dep!r} -> {spec['path']!r} resolves to {target} with no project metadata"
            )


def test_version_attributes_match_pyproject() -> None:
    """Where a package defines __version__, it must equal pyproject's.

    Reads the source file rather than importing: the venv's editable
    installs point at the main checkout, which lags this worktree until
    merge.
    """
    import re

    for name, init_rel in (
        ("aitbc-agent-sdk", "src/aitbc_agent/__init__.py"),
        ("aitbc-agent-core", "src/aitbc_agent_core/__init__.py"),
    ):
        init = PYPROJECTS[name].parent / init_rel
        match = re.search(r'__version__\s*=\s*["\']([^"\']+)["\']', init.read_text())
        assert match, f"{init}: no __version__ literal"
        data = _load(name)
        pkg_version = data.get("project", {}).get("version") or data["tool"]["poetry"]["version"]
        assert match.group(1) == pkg_version, f"{init.name}: __version__={match.group(1)} != pyproject {pkg_version}"
