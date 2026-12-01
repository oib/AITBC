"""Scratch-only behavioral pins for the ZK receipt analyzer gate (#3652)."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


@dataclass
class Harness:
    script: Path
    wrapper: Path
    contracts: Path
    env: dict[str, str]
    node: str | None


_ANALYZER_STUB = r"""#!/usr/bin/env python3
import json
import os
import sys
from pathlib import Path

tool = Path(sys.argv[0]).name
mode = os.environ.get("ANALYZER_MODE", "clean")

if tool == "slither":
    target = Path(sys.argv[1])
    if target.name != "ZKReceiptVerifier.sol" or not target.is_file():
        sys.exit(90)
    report = Path(sys.argv[sys.argv.index("--json") + 1])
    if mode == "fail":
        sys.exit(9)
    if mode == "malformed":
        report.write_text("not-json", encoding="utf-8")
        sys.exit(0)
    finding = {"impact": "High"} if mode == "high" else None
    detectors = [finding] if finding else []
    payload = {"success": True, "error": None, "results": {"detectors": detectors} if detectors else {}}
    report.write_text(json.dumps(payload), encoding="utf-8")
    sys.exit(0)

if tool == "myth":
    if sys.argv[1] != "analyze":
        sys.exit(91)
    target = Path(sys.argv[2])
    if target.name != "ZKReceiptVerifier.sol" or not target.is_file():
        sys.exit(90)
    if mode == "fail":
        sys.exit(9)
    if mode == "malformed":
        print("not-json")
        sys.exit(0)
    finding = {"severity": "High"} if mode == "high" else None
    issues = [finding] if finding else []
    print(json.dumps({"success": True, "error": None, "issues": issues}))
    sys.exit(0)

sys.exit(92)
"""


def _link(bin_dir: Path, name: str, source: str | None = None) -> None:
    resolved = source or shutil.which(name)
    assert resolved is not None, f"required test harness executable missing: {name}"
    os.symlink(resolved, bin_dir / name)


def _harness(tmp_path: Path, *, mode: str = "clean", analyzers: tuple[str, ...] = ("slither", "myth")) -> Harness:
    contracts = tmp_path / "contracts"
    scripts = contracts / "scripts"
    sources = contracts / "contracts"
    scripts.mkdir(parents=True)
    sources.mkdir()

    script = scripts / "security-analysis.sh"
    wrapper = scripts / "validate_contracts.js"
    shutil.copy2(ROOT / "contracts/scripts/security-analysis.sh", script)
    shutil.copy2(ROOT / "contracts/scripts/validate_contracts.js", wrapper)
    script.chmod(0o755)
    (sources / "ZKReceiptVerifier.sol").write_text("// dummy verifier source\n", encoding="utf-8")

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    _link(bin_dir, "bash")
    _link(bin_dir, "python3", sys.executable)
    for name in ("dirname", "mktemp", "mkdir", "date", "tee", "grep"):
        _link(bin_dir, name)
    node = shutil.which("node")
    if node is not None:
        _link(bin_dir, "node", node)

    stub = tmp_path / "analyzer_stub.py"
    stub.write_text(_ANALYZER_STUB, encoding="utf-8")
    stub.chmod(0o755)
    for analyzer in analyzers:
        os.symlink(stub, bin_dir / analyzer)

    env = {
        "PATH": str(bin_dir),
        "ANALYZER_MODE": mode,
        "HOME": str(tmp_path),
    }
    return Harness(script=script, wrapper=wrapper, contracts=contracts, env=env, node=node)


def _run_script(harness: Harness, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [str(harness.script), *args],
        env=harness.env,
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )


def test_default_clean_analysis_succeeds_in_scratch_copy(tmp_path: Path) -> None:
    harness = _harness(tmp_path)
    result = _run_script(harness)
    assert result.returncode == 0, result.stderr + result.stdout
    assert "Selected analyzers passed" in result.stdout

    report_dirs = list((harness.contracts / "reports").glob("analysis.*"))
    assert len(report_dirs) == 1
    assert (report_dirs[0] / "slither.json").is_file()
    assert (report_dirs[0] / "myth.json").is_file()


@pytest.mark.parametrize(("tool", "flag"), [("slither", "--slither-only"), ("myth", "--mythril-only")])
@pytest.mark.parametrize("mode", ["fail", "high", "malformed"])
def test_selected_analyzer_failure_high_or_malformed_report_fails(tmp_path: Path, tool: str, flag: str, mode: str) -> None:
    harness = _harness(tmp_path, mode=mode)
    result = _run_script(harness, flag)
    assert result.returncode != 0
    assert tool in result.stderr


@pytest.mark.parametrize(("missing", "flag"), [("slither", "--slither-only"), ("myth", "--mythril-only")])
def test_missing_selected_analyzer_fails_closed(tmp_path: Path, missing: str, flag: str) -> None:
    analyzers = tuple(tool for tool in ("slither", "myth") if tool != missing)
    harness = _harness(tmp_path, analyzers=analyzers)
    result = _run_script(harness, flag)
    assert result.returncode != 0
    assert f"Required analyzer dependency missing: {missing}" in result.stderr


def test_legacy_wrapper_propagates_gate_failure(tmp_path: Path) -> None:
    harness = _harness(tmp_path, mode="fail")
    node = harness.node
    if node is None:
        pytest.skip("node is not installed on this test host")
    (harness.contracts / "package.json").write_text('{"type":"module"}\n', encoding="utf-8")
    result = subprocess.run(
        [node, str(harness.wrapper), "--slither-only"],
        env=harness.env,
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    assert result.returncode == 1, result.stderr
    assert "slither failed" in result.stderr


def test_invalid_flag_is_usage_error(tmp_path: Path) -> None:
    harness = _harness(tmp_path)
    result = _run_script(harness, "--invalid")
    assert result.returncode == 2
    assert "Usage:" in result.stderr
