from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.parametrize("platform", [".github", ".gitea"])
def test_root_ci_runs_governance_forge_suite(platform):
    steps = yaml.safe_load((ROOT / platform / "workflows/ci.yml").read_text(encoding="utf-8"))["jobs"]["contracts"]["steps"]
    dirs = {
        step.get("working-directory")
        for step in steps
        if step.get("run", "").split()[:2] == ["forge", "test"] and "if" not in step and not step.get("continue-on-error")
    }
    assert {"contracts", "contracts/governance"} <= dirs
