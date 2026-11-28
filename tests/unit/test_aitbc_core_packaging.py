"""#3270: aitbc-core's setuptools config must ship the ``aitbc_core`` package.

``packages.find`` used ``where = ["aitbc_core"]``, which treats the package
*contents* as the distribution root — the wheel installed top-level
``manifest`` and ``plugins`` modules that shadow any same-named package in
the venv, and nothing named ``aitbc_core``. These pins read the pyproject
config directly (setuptools is not a test dependency) and assert the find
rules resolve to the real package namespace.
"""

from __future__ import annotations

import tomllib
from fnmatch import fnmatch
from pathlib import Path

PKG_ROOT = Path(__file__).resolve().parents[2] / "packages" / "aitbc-core"
PYPROJECT = PKG_ROOT / "pyproject.toml"


def _find_config() -> dict:
    with PYPROJECT.open("rb") as fh:
        data = tomllib.load(fh)
    return data["tool"]["setuptools"]["packages"]["find"]


def _candidate_packages() -> list[str]:
    """Dotted package names under the project root, mirroring find_packages."""
    found = []
    for path in sorted(PKG_ROOT.rglob("__init__.py")):
        rel = path.parent.relative_to(PKG_ROOT)
        if str(rel) == ".":
            continue
        parts = rel.parts
        if all(p.isidentifier() for p in parts):
            found.append(".".join(parts))
    return found


def test_find_does_not_treat_package_contents_as_root():
    cfg = _find_config()
    where = cfg.get("where", ["."])
    # where=["aitbc_core"] is the defect: it makes `manifest`/`plugins`
    # top-level distributions instead of aitbc_core.* subpackages.
    assert "aitbc_core" not in where
    assert where == ["."]


def test_find_include_covers_only_aitbc_core_namespace():
    cfg = _find_config()
    include = cfg.get("include", ["*"])
    assert any(fnmatch("aitbc_core", pat) or fnmatch("aitbc_core.plugins", pat) for pat in include)
    # No bare top-level names may be shipped.
    for top_level in ("manifest", "plugins"):
        assert not any(fnmatch(top_level, pat) for pat in include)


def test_project_layout_matches_find_rules():
    """The discovered packages must actually exist under the project root."""
    cfg = _find_config()
    where = cfg.get("where", ["."])
    assert where == ["."]
    include = cfg.get("include", ["*"])
    candidates = _candidate_packages()
    shipped = [p for p in candidates if any(fnmatch(p, pat) for pat in include)]
    # aitbc_core itself plus its subpackages — and nothing outside the namespace.
    assert "manifest" not in shipped and "plugins" not in shipped
    assert any(p == "aitbc_core" or p.startswith("aitbc_core.") for p in shipped)
