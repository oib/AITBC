"""#3276 — package READMEs must match the real public API.

Five package READMEs drifted from the code they document: aitbc-crypto
documented a ``KeyPair``/``sign_message``/ZK-proof API that does not
exist (plus a fabricated third-party-audit claim), aitbc-shared
documented a ``MarketBid`` model that was never written,
aitbc-agent-core named a ``test`` poetry group that does not exist,
aitbc-sdk's wallet example claimed ``fee=360000`` was the "0.01 AIT
default" while the code default is ``36``, and aitbc-agent-sdk showed
assigning ``agent.coordinator_url`` after construction — which cannot
redirect the already-built ``http_client``.

For every README this suite:

- extracts each ``python`` fence and resolves every ``from <pkg> import
  ...`` / ``import <pkg>...`` statement against the *installed* package —
  a fabricated module path or export name fails here;
- executes the aitbc-crypto fences end-to-end (they are self-contained
  and offline, so "the docs run" is a real check, not a syntax check);
- pins the specific drifts fixed in this change so they cannot silently
  return.
"""

from __future__ import annotations

import importlib
import re
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]

# (README path relative to repo root, package import root)
PACKAGES = [
    ("packages/py/aitbc-crypto/README.md", "aitbc_crypto"),
    ("packages/py/aitbc-sdk/README.md", "aitbc_sdk"),
    ("packages/py/aitbc-agent-sdk/README.md", "aitbc_agent"),
    ("packages/py/aitbc-agent-core/README.md", "aitbc_agent_core"),
    ("packages/aitbc-shared/README.md", "aitbc_shared"),
]

FENCE_RE = re.compile(r"```python\n(.*?)```", re.DOTALL)
FROM_IMPORT_RE = re.compile(r"^\s*from\s+([A-Za-z_][\w.]*)\s+import\s+(\([^)]*\)|[^\n]+)", re.MULTILINE)
PLAIN_IMPORT_RE = re.compile(r"^\s*import\s+([A-Za-z_][\w.]*(?:\s*,\s*[A-Za-z_][\w.]*)*)", re.MULTILINE)


def _readme_path(rel: str) -> Path:
    return REPO_ROOT / rel


def _python_fences(rel: str) -> list[str]:
    text = _readme_path(rel).read_text(encoding="utf-8")
    return FENCE_RE.findall(text)


def _imported_names(names_src: str) -> list[str]:
    """Parse the names side of a ``from X import ...`` clause."""
    cleaned = names_src.strip().strip("()").replace("\n", " ")
    out = []
    for part in cleaned.split(","):
        part = part.strip()
        if not part or part == "*":
            continue
        # "name as alias" -> name; strip trailing comments/parens
        name = part.split(" as ")[0].split("#")[0].strip().rstrip(")")
        if re.fullmatch(r"[A-Za-z_]\w*", name):
            out.append(name)
    return out


def _package_imports(fence: str, root: str) -> list[tuple[str, str, str]]:
    """Yield (kind, module, name) for imports rooted at ``root``."""
    found = []
    for m in FROM_IMPORT_RE.finditer(fence):
        module, names_src = m.group(1), m.group(2)
        if module == root or module.startswith(root + "."):
            for name in _imported_names(names_src):
                found.append(("from", module, name))
    for m in PLAIN_IMPORT_RE.finditer(fence):
        for dotted in m.group(1).split(","):
            module = dotted.strip()
            if module == root or module.startswith(root + "."):
                found.append(("import", module, ""))
    return found


@pytest.mark.parametrize("rel,root", PACKAGES, ids=[p[1] for p in PACKAGES])
def test_readme_package_imports_resolve(rel: str, root: str) -> None:
    """Every package-rooted import in the README's python fences must
    resolve to a real module and real exported names."""
    failures = []
    for fence in _python_fences(rel):
        for kind, module, name in _package_imports(fence, root):
            try:
                mod = importlib.import_module(module)
            except ImportError as exc:
                failures.append(f"{rel}: cannot import {module}: {exc}")
                continue
            if kind == "from" and name and not hasattr(mod, name):
                failures.append(f"{rel}: {module} has no attribute {name!r}")
    assert not failures, "\n".join(failures)


def test_crypto_readme_examples_execute() -> None:
    """The aitbc-crypto README's python fences run end-to-end offline."""
    fences = _python_fences("packages/py/aitbc-crypto/README.md")
    assert fences, "crypto README has no python fences to execute"
    for i, fence in enumerate(fences):
        ns: dict = {}
        exec(compile(fence, f"<crypto-readme-fence-{i}>", "exec"), ns)


def test_no_fabricated_api_references() -> None:
    """Pin the specific drifts fixed in #3276 so they cannot return."""
    crypto = _readme_path("packages/py/aitbc-crypto/README.md").read_text()
    for gone in (
        "KeyPair",
        "sign_message",
        "verify_signature",
        "aitbc_crypto.zk",
        "aitbc_crypto.receipts",
        "third-party security",
        "tests/security",
    ):
        assert gone not in crypto, f"fabricated reference returned: {gone}"

    shared = _readme_path("packages/aitbc-shared/README.md").read_text()
    assert "MarketBid" not in shared

    agent_core = _readme_path("packages/py/aitbc-agent-core/README.md").read_text()
    assert "--with test" not in agent_core
    assert "--with dev" in agent_core

    sdk = _readme_path("packages/py/aitbc-sdk/README.md").read_text()
    assert "0.01 AIT default" not in sdk

    agent_sdk = _readme_path("packages/py/aitbc-agent-sdk/README.md").read_text()
    # The old example assigned coordinator_url post-construction, which
    # cannot redirect the already-built http_client.
    assert "agent.coordinator_url = " not in agent_sdk
    assert "coordinator_url=" in agent_sdk
