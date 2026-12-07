#!/usr/bin/env python3
"""Fail-closed env-key manifest gate (#4423).

``docs/deployment/fail-closed-keys.yaml`` is the register of env keys that
fail closed when unset. For every ``state: active`` row this gate asserts:

- each ``env_examples`` file exists and carries a ``NAME=`` assignment
  (an example that does not name the key is how #4413 shipped unset);
- each ``documented_in`` file exists and names the key;
- ``units`` is non-empty and ``read_in`` names a real path.

``pending`` rows must name ``issue:``; ``deliberately-unset`` rows must
name ``reason:``. Anything else fails.

Run::

    python3 scripts/ci/check-failclosed-keys.py
"""

from __future__ import annotations

import re
import sys
from pathlib import Path
from typing import Any

import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
MANIFEST = REPO_ROOT / "docs" / "deployment" / "fail-closed-keys.yaml"

STATES = {"active", "pending", "deliberately-unset"}


def _fail(msg: str) -> None:
    print(f"failclosed-keys: {msg}", file=sys.stderr)


def _check_references(name: str, row: dict[str, Any]) -> list[str]:
    """env_examples/documented_in presence + key carriage for active rows."""
    errors: list[str] = []
    examples = row.get("env_examples") or []
    documented = row.get("documented_in")
    if not examples and not documented:
        return [f"{name}: active rows need env_examples or documented_in"]
    for rel in examples:
        path = REPO_ROOT / str(rel)
        if not path.exists():
            errors.append(f"{name}: env example missing: {rel}")
            continue
        text = path.read_text(encoding="utf-8", errors="replace")
        if not re.search(rf"(?m)^{re.escape(name)}\s*=", text):
            errors.append(f"{name}: env example does not carry the key: {rel}")
    if documented:
        path = REPO_ROOT / str(documented)
        if not path.exists():
            errors.append(f"{name}: documented_in missing: {documented}")
        elif name not in path.read_text(encoding="utf-8", errors="replace"):
            errors.append(f"{name}: {documented} does not name the key")
    return errors


def _validate_row(row: dict[str, Any]) -> tuple[str, list[str]]:
    """(name, errors) for one manifest row; name is '' when unusable."""
    name = row.get("name")
    if not name or not isinstance(name, str):
        return "", ["missing name"]
    errors: list[str] = []

    state = row.get("state")
    if state not in STATES:
        return name, [f"{name}: state must be one of {sorted(STATES)}, got {state!r}"]
    if state == "pending" and not row.get("issue"):
        errors.append(f"{name}: pending rows must name issue:")
    if state == "deliberately-unset" and not row.get("reason"):
        errors.append(f"{name}: deliberately-unset rows must name reason:")
    if not row.get("fails_closed"):
        errors.append(f"{name}: missing fails_closed description")
    if not row.get("read_in"):
        errors.append(f"{name}: missing read_in")
    elif not (REPO_ROOT / str(row["read_in"])).exists():
        errors.append(f"{name}: read_in path does not exist: {row['read_in']}")
    if not row.get("units"):
        errors.append(f"{name}: missing units")
    if state == "active":
        errors.extend(_check_references(name, row))
    return name, errors


def main() -> int:
    if not MANIFEST.exists():
        _fail(f"missing manifest {MANIFEST.relative_to(REPO_ROOT)}")
        return 1
    doc = yaml.safe_load(MANIFEST.read_text(encoding="utf-8"))
    keys = (doc or {}).get("keys") or []
    if not keys:
        _fail("manifest has no keys")
        return 1

    errors: list[str] = []
    seen: set[str] = set()
    for i, row in enumerate(keys):
        name, row_errors = _validate_row(row)
        errors.extend(f"keys[{i}]: {e}" if not name else e for e in row_errors)
        if name:
            if name in seen:
                errors.append(f"{name}: duplicate row")
            seen.add(name)

    if errors:
        for e in errors:
            _fail(e)
        return 1
    active = sum(1 for r in keys if r.get("state") == "active")
    print(f"failclosed-keys: {len(keys)} rows ok ({active} active)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
