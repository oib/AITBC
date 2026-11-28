"""Pins for #3291 — trading service doc/unit/example hygiene.

The audit found: a PYTHONPATH entry pointing at a nonexistent
``packages/py/aitbc-core/src`` path, duplicated systemd hardening
comment blocks, an unused wrapper script, a README describing a
"shop" portfolio/order node the service is not, a fake "Production
Trading Engine" demo with unauthenticated order endpoints and random
fills, and an alembic docstring citing a pg_stat census the fleet
(SQLite) cannot have produced.
"""

from __future__ import annotations

import re
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
TRADING = REPO / "apps" / "trading"
UNIT = TRADING / "aitbc-trading.service"


def test_unit_pythonpath_has_no_nonexistent_package_path() -> None:
    text = UNIT.read_text()
    pp = re.search(r'^Environment="PYTHONPATH=([^"]+)"', text, re.M)
    assert pp, "PYTHONPATH Environment line missing"
    entries = [e for e in pp.group(1).split(":") if e and e != "$PYTHONPATH"]
    for entry in entries:
        repo_rel = entry.removeprefix("/opt/aitbc")
        # /opt/aitbc mirrors the repo root on live nodes; verify the
        # repo-relative tail exists in the checkout.
        assert (REPO / repo_rel.lstrip("/")).exists(), f"PYTHONPATH entry {entry!r} does not exist in the repo"
    assert not any("aitbc-core/src" in e for e in entries)


def test_unit_hardening_blocks_not_duplicated() -> None:
    text = UNIT.read_text()
    for marker, expected in (
        ("# Security hardening", 0),
        ("# AITBC security hardening", 1),
        ("ReadWritePaths=", 1),
        ("WatchdogSec", 1),
    ):
        assert text.count(marker) == expected, f"{marker!r} appears {text.count(marker)}x, expected {expected}"


def test_wrapper_script_and_references_removed() -> None:
    assert not (TRADING / "aitbc-trading-wrapper.py").exists()
    offenders = [p for p in REPO.rglob("*.md") if "aitbc-trading-wrapper" in p.read_text(errors="replace")] + [
        p
        for p in REPO.rglob("*.py")
        if p != Path(__file__).resolve() and "aitbc-trading-wrapper" in p.read_text(errors="replace")
    ]
    assert offenders == [], f"stale wrapper references: {offenders}"


def test_fake_production_engine_example_removed() -> None:
    assert not (TRADING / "examples").exists()
    offenders = [
        p
        for p in TRADING.rglob("*.py")
        if re.search(r"random\.(random|uniform|choice).*fill|Production Trading Engine", p.read_text(errors="replace"))
    ]
    assert offenders == []


def test_readme_describes_real_service() -> None:
    text = (TRADING / "README.md").read_text()
    assert "shop" not in text.lower().split("node type")[0] or "shop" not in text.lower()
    assert "portfolio management, order execution, market data ingestion" not in text
    assert "inter-chain" in text.lower() or "inter_chain" in text
    assert "offer" in text.lower()
    # real file count, not the stale "7 Python file(s)" claim
    assert "7 Python" not in text
    py_count = len(list((TRADING / "src").rglob("*.py")))
    assert py_count > 20


def test_migration_docstring_does_not_cite_pg_stat() -> None:
    text = (TRADING / "alembic" / "versions" / "007_v1840_dead_table_drop.py").read_text()
    doc = text.split('"""')[1]
    assert "pg_stat_user_tables" not in doc or "no\npg_stat" in doc or "no pg_stat" in doc.lower().replace("\n", " ")
    assert "SQLite" in doc
