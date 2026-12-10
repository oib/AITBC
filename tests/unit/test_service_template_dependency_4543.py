"""#4543 — production Jinja2 template imports must be declared install-time deps."""

from __future__ import annotations

import ast
import tomllib
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
TEMPLATE_MODULES = {"fastapi.templating", "starlette.templating", "jinja2"}


def production_template_consumers() -> list[str]:
    consumers: list[str] = []
    for source in sorted((REPO_ROOT / "apps").glob("*/src/**/*.py")):
        tree = ast.parse(source.read_text(), filename=str(source))
        found = False
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module in TEMPLATE_MODULES:
                found = True
            elif isinstance(node, ast.Import) and any(alias.name.split(".", 1)[0] == "jinja2" for alias in node.names):
                found = True
            if found:
                consumers.append(str(source.relative_to(REPO_ROOT)))
                break
    return consumers


def test_jinja2_is_declared_when_service_main_paths_use_templates() -> None:
    consumers = production_template_consumers()
    assert any(path.startswith("apps/pool-hub/") for path in consumers)

    pyproject = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text())
    dependencies = pyproject["tool"]["poetry"]["dependencies"]
    assert dependencies.get("jinja2") == "3.1.6", (
        "production services import Jinja2Templates; jinja2 must be an unconditional root dependency "
        "because app pyprojects deliberately centralise runtime dependencies"
    )

    requirements = (REPO_ROOT / "requirements.txt").read_text().splitlines()
    assert any(line.startswith("jinja2==3.1.6 ;") for line in requirements), (
        "the default requirements export must install jinja2 unconditionally"
    )
