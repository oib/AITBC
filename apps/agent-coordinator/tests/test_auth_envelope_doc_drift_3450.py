"""#3450: messaging docs must match the implemented auth/envelope behavior.

The audit found four drifts: comments/spec claimed the signature mode
defaults to ``disabled`` (it is ``enforce``), route docstrings claimed
``advisory`` keeps open reads (anonymous callers get 401 since #1846),
``authorize_*`` calls sat above route docstrings turning them into dead
string literals, and the envelope spec described ciphertext signing and
re-verifiable stored envelopes that do not exist.

These pins scan the shipped sources — they fail on the pre-fix tree.
"""

from __future__ import annotations

import ast
from pathlib import Path

ROUTERS = Path(__file__).resolve().parents[1] / "src" / "agent_app" / "routers"
APP_SRC = Path(__file__).resolve().parents[1] / "src" / "agent_app"
SPEC = Path(__file__).resolve().parents[3] / "docs" / "agent-coordinator" / "agent-signed-envelopes.md"


def _router_sources() -> list[Path]:
    return sorted(ROUTERS.glob("*.py"))


def _shadowed_docstrings() -> list[str]:
    """Functions whose second statement is a bare string — a docstring the
    ``authorize_*`` call above it silently shadowed."""
    hits = []
    for path in _router_sources():
        tree = ast.parse(path.read_text())
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and len(node.body) > 1:
                second = node.body[1]
                if (
                    isinstance(second, ast.Expr)
                    and isinstance(second.value, ast.Constant)
                    and isinstance(second.value.value, str)
                ):
                    hits.append(f"{path.name}:{second.lineno} {node.name}")
    return hits


def test_no_route_docstring_is_shadowed_by_auth_call() -> None:
    assert _shadowed_docstrings() == []


def test_no_source_claims_disabled_is_the_default_mode() -> None:
    offenders = []
    for path in APP_SRC.rglob("*.py"):
        for i, line in enumerate(path.read_text().splitlines(), 1):
            if "(the in-code default)" in line:
                offenders.append(f"{path.name}:{i}")
    assert offenders == []


def test_no_docstring_claims_advisory_keeps_open_reads() -> None:
    offenders = []
    for path in _router_sources():
        for i, line in enumerate(path.read_text().splitlines(), 1):
            if "advisory/disabled keep the open" in line:
                offenders.append(f"{path.name}:{i}")
    assert offenders == []


def test_advisory_docstrings_acknowledge_anonymous_401() -> None:
    """Every 'advisory logs and allows' claim must mention the anonymous 401."""
    offenders = []
    for path in _router_sources():
        text = path.read_text()
        for i, line in enumerate(text.splitlines(), 1):
            if "logs and allows" in line and "rejects anonymous" not in line:
                offenders.append(f"{path.name}:{i}: {line.strip()[:80]}")
    assert offenders == []


def test_spec_documents_enforce_default_and_unverifiable_storage() -> None:
    spec = SPEC.read_text()
    assert "default `disabled` in code" not in spec
    assert "default **`enforce`**" in spec
    assert "cannot re-run the §5 check verbatim" in spec or "not implemented" in spec
