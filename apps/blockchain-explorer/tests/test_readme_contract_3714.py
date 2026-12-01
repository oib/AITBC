"""README route and configuration contract pins for blockchain explorer (#3714)."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize(
    ("relpath", "verb", "route"),
    [
        ("main.py", "GET", "/health"),
        ("routers/status_public.py", "GET", "/api/status/public"),
        ("routers/journal.py", "GET", "/api/journal/recent"),
        ("routers/journal.py", "GET", "/api/journal/counts"),
        ("routers/csp.py", "POST", "/api/csp-report"),
    ],
)
def test_readme_documents_declared_route(relpath: str, verb: str, route: str) -> None:
    source = (ROOT / relpath).read_text(encoding="utf-8")
    readme = (ROOT / "README.md").read_text(encoding="utf-8")

    assert f'.{verb.lower()}("{route}"' in source
    assert f"`{verb} {route}`" in readme or f"`{route}`" in readme


def test_readme_does_not_offer_a_nonexistent_rpc_override() -> None:
    readme = (ROOT / "README.md").read_text(encoding="utf-8")

    assert re.search(r"^- `BLOCKCHAIN_RPC_URL`", readme, re.MULTILINE) is None
    assert "`BLOCKCHAIN_RPC_URL` is a code constant" in readme
