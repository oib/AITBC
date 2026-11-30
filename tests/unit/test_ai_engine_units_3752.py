"""Pins for AUDIT-AI-UNITS-CANNOT-START-1 (#3752).

The ai-engine shipped four units but only ``aitbc-ai.service`` has a real
app (the ``examples/`` job service, retargeted by #3753). The other three
launched coordinator-api modules that do not exist
(``adaptive_learning_app``, ``modality_optimization_app``,
``multimodal_app``), and ``aitbc-ai.service`` itself set no PYTHONPATH.

The phantom units are deleted; their registrations in
``unify_service_users.sh`` / ``harden-systemd-services.py`` and the docs
rows describing them as deployed are removed; ``aitbc-ai.service`` pins
PYTHONPATH like the sibling shop units.
"""

from __future__ import annotations

import re
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
AI_ENGINE = REPO / "apps" / "ai-engine"

PHANTOM_UNITS = (
    "aitbc-learning.service",
    "aitbc-modality-optimization.service",
    "aitbc-multimodal.service",
)

# Live docs/scripts that must not keep describing the phantom units. Frozen
# historical records (release logs, archives, generated manifests) are out
# of scope — they describe the tree as it was.
LIVE_DOCS = (
    REPO / "docs" / "apps" / "README.md",
    REPO / "docs" / "getting-started" / "setup-service-selection.md",
    REPO / "docs" / "reference" / "SERVICE_PORTS.md",
    REPO / "docs" / "architecture" / "active_apps.md",
    REPO / "docs" / "architecture" / "8_codebase-structure.md",
    REPO / "docs" / "ops" / "env-orphan-cleanup-runbook.md",
    REPO / "apps" / "ai-engine" / "README.md",
)


def test_phantom_unit_files_deleted() -> None:
    for name in PHANTOM_UNITS:
        assert not (AI_ENGINE / name).exists(), f"{name} still ships but its app does not exist"


def test_phantom_units_unregistered() -> None:
    unify = (REPO / "scripts" / "deployment" / "unify_service_users.sh").read_text()
    harden = (REPO / "scripts" / "utils" / "harden-systemd-services.py").read_text()
    for name in PHANTOM_UNITS:
        assert name not in unify, f"{name} still in unify_service_users allow-list"
        assert name not in harden, f"{name} still in harden-systemd-services list"


def test_aitbc_ai_unit_sets_pythonpath() -> None:
    unit = (AI_ENGINE / "aitbc-ai.service").read_text()
    m = re.search(r'^Environment="PYTHONPATH=([^"]+)"', unit, re.M)
    assert m, "aitbc-ai.service sets no PYTHONPATH — `import aitbc` depends on venv .pth resolution"
    assert "/opt/aitbc" in m.group(1)


def test_live_docs_do_not_advertise_phantom_units() -> None:
    offenders = []
    for doc in LIVE_DOCS:
        text = doc.read_text()
        for name in PHANTOM_UNITS:
            if name in text:
                offenders.append(f"{doc.relative_to(REPO)}: {name}")
    assert not offenders, "live docs still describe deleted units:\n" + "\n".join(offenders)


def test_ai_engine_readme_matches_shipped_units() -> None:
    readme = (AI_ENGINE / "README.md").read_text()
    shipped = sorted(p.name for p in AI_ENGINE.glob("aitbc-*.service"))
    assert shipped == ["aitbc-ai.service"], f"unexpected ai-engine units: {shipped}"
    for name in shipped:
        assert name in readme, f"{name} missing from apps/ai-engine/README.md"
