"""#3694 pins: api-gateway README/docstring hygiene.

The June skeleton stub got its own facts wrong (2 source files → 4,
"all nodes" → hub+node2, a docs/apps page that does not exist),
docs/api/README.md claimed /ready is unauthenticated though the
gateway's sits behind verify_auth, and main.py's "docstring" followed
two imports so it was never a docstring.
"""

import ast
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]
README = REPO_ROOT / "apps/api-gateway/README.md"
API_DOCS = REPO_ROOT / "docs/api/README.md"
MAIN = REPO_ROOT / "apps/api-gateway/src/api_gateway/main.py"


def test_readme_is_not_the_skeleton_stub() -> None:
    text = README.read_text()
    assert "Skeleton stub" not in text
    assert "2 Python file(s)" not in text
    # real facts from the current code
    assert "4 Python files" in text
    assert "proxy_upstream.py" in text and "proxy_route.py" in text


def test_readme_node_placement_is_hub_and_node2() -> None:
    text = README.read_text()
    assert "hub and node2" in text
    # the bare 'all' node-type claim must not come back
    assert "## Node Type\n\nall" not in text


def test_readme_links_only_existing_docs() -> None:
    text = README.read_text()
    # docs/apps has no api-gateway page — the README must not cite one
    assert "docs/apps/api-gateway" not in text
    assert "../../docs/api/README.md" in text


def test_api_docs_ready_auth_exception() -> None:
    text = API_DOCS.read_text()
    assert "api-gateway" in text.split("/ready` is unauthenticated", 1)[1][:600]


def test_main_module_docstring_is_first_statement() -> None:
    tree = ast.parse(MAIN.read_text())
    assert ast.get_docstring(tree) is not None
    first = tree.body[0]
    assert isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant)


def test_main_imports_follow_the_docstring() -> None:
    lines = MAIN.read_text().splitlines()
    # no import may precede the closing docstring quotes
    doc_end = next(i for i, line in enumerate(lines) if line.strip() == '"""' and i > 0)
    for line in lines[:doc_end]:
        assert not line.startswith(("import ", "from "))
    # the two formerly-leading imports now live in the import block
    assert "from aitbc.constants import BLOCKCHAIN_RPC_URL" in "\n".join(lines[:40])
    assert "Annotated" in "\n".join(lines[:20])
