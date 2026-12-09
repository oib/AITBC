"""#4513 pins: unit files must not reference aitbc units absent from the repo.

Why: systemd keeps inactive not-found skeleton units alive as long as any live
unit file references them (After/Before/Wants/Requires/...). When a service is
removed from the repo but sibling unit files still name it, the ghosts persist
on every node forever — daemon-reload and reset-failed do not purge them. The
removal procedure then cannot complete teardown. This invariant makes the class
impossible: every cross-unit reference must resolve to a unit file that exists
in the repo inventory.
"""

import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
UNIT_RE = re.compile(r"\b(aitbc-[a-z0-9-]+\.service)\b")
DEP_LINE_RE = re.compile(r"^\s*(After|Before|Wants|Requires|BindsTo|PartOf|Conflicts)=")


def _unit_inventory() -> dict[str, Path]:
    inventory: dict[str, Path] = {}
    for path in REPO_ROOT.rglob("aitbc-*.service"):
        if any(part in {".git", "venv", "node_modules"} for part in path.parts):
            continue
        inventory[path.name] = path
    return inventory


def _dependency_lines(path: Path):
    for lineno, line in enumerate(path.read_text().splitlines(), start=1):
        if DEP_LINE_RE.match(line):
            yield lineno, line


def test_no_unit_file_references_absent_aitbc_units() -> None:
    inventory = _unit_inventory()
    dangling: list[str] = []
    for name, path in sorted(inventory.items()):
        for lineno, line in _dependency_lines(path):
            for ref in UNIT_RE.findall(line):
                if ref != name and ref not in inventory:
                    dangling.append(f"{path.relative_to(REPO_ROOT)}:{lineno} references absent unit {ref}")
    assert not dangling, "ghost-pinning references found:\n" + "\n".join(dangling)


def test_inventory_is_nonempty() -> None:
    assert len(_unit_inventory()) >= 20
