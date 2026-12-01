"""AUDIT-SCR-MANUAL-CI-SUITE-WITH-ZERO-TESTS-COUNTS-AS-PASS-1 (#3199).

run-suite-manual.sh recorded pytest's rc but only synthesized a failure on
124 or a missing junit — a suite whose path list collects nothing exits rc 5
with an empty testsuite, which the verdict printed as ``PASS 0p`` and counted
green. Two halves are pinned here: the remote ``run_pytest`` rc handling
(text-level, it lives in a remote heredoc) and the local verdict python
(extracted and executed verbatim, same as test_manual_gate_known_red.py).
"""

import re
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT = REPO_ROOT / "scripts" / "ci" / "run-suite-manual.sh"


def _verdict_src() -> str:
    body = SCRIPT.read_text()
    m = re.search(r"python3 - \"\$OUT_DIR\" \"\$KNOWN_RED\" <<'PY'\n(.*?)\nPY\n", body, re.S)
    assert m, "verdict heredoc not found in run-suite-manual.sh"
    return m.group(1)


def _run_pytest_src() -> str:
    body = SCRIPT.read_text()
    m = re.search(r"run_pytest\(\) \{.*?\n\}", body, re.S)
    assert m, "run_pytest function not found in run-suite-manual.sh"
    return m.group(0)


def _write_suite(out_dir: Path, name: str, tests: int, failures: int = 0, skipped: int = 0, rc: int = 0) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "results.tsv").write_text(f"{name}\t{rc}\t3\n")
    cases = ""
    # junit_skip emits tests="0" while still carrying one skipped testcase.
    for i in range(max(tests, failures + skipped)):
        inner = ""
        if i < failures:
            inner = "<failure>see log</failure>"
        elif i < failures + skipped:
            inner = '<skipped message="skip"/>'
        cases += f'<testcase classname="t" name="case{i}" time="0">{inner}</testcase>'
    xml = (
        f'<?xml version="1.0"?><testsuite name="{name}" tests="{tests}" failures="{failures}" '
        f'skipped="{skipped}" errors="0">{cases}</testsuite>'
    )
    (out_dir / f"{name}.xml").write_text(xml)


def _run_verdict(out_dir: Path, known: Path) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-", str(out_dir), str(known)],
        input=_verdict_src(),
        capture_output=True,
        text=True,
    )


class TestRemoteRcHandling:
    """The remote run_pytest must fail the suite on pytest rc 5 (and other
    non-0/1 exits), not only on 124 or a missing junit."""

    def test_rc5_synthesizes_failure(self):
        src = _run_pytest_src()
        assert '"$rc" -eq 5' in src
        assert "no tests collected" in src

    def test_other_nonzero_rc_fails(self):
        src = _run_pytest_src()
        assert '"$rc" -ne 0' in src and '"$rc" -ne 1' in src


class TestVerdictZeroTests:
    def test_empty_testsuite_is_new_red(self, tmp_path):
        out = tmp_path / "out"
        known = tmp_path / "known.txt"
        known.write_text("# empty\n")
        # pytest rc=5 shape: junit exists, tests=0, nothing failed/skipped.
        _write_suite(out, "required", tests=0, rc=5)
        r = _run_verdict(out, known)
        assert r.returncode == 1
        assert "NEW-RED" in r.stdout
        assert "zero tests" in r.stdout

    def test_empty_testsuite_not_tolerable_by_known_red(self, tmp_path):
        out = tmp_path / "out"
        known = tmp_path / "known.txt"
        # Even a wildcard-looking tolerance cannot absorb it: the failure id
        # is suite::<no-tests-collected>, unlisted here.
        known.write_text("check::required\told debt\n")
        _write_suite(out, "required", tests=0, rc=5)
        r = _run_verdict(out, known)
        assert r.returncode == 1

    def test_normal_pass_still_green(self, tmp_path):
        out = tmp_path / "out"
        known = tmp_path / "known.txt"
        known.write_text("# empty\n")
        _write_suite(out, "required", tests=10, rc=0)
        r = _run_verdict(out, known)
        assert r.returncode == 0
        assert "PASS" in r.stdout

    def test_all_skipped_suite_still_skips(self, tmp_path):
        out = tmp_path / "out"
        known = tmp_path / "known.txt"
        known.write_text("# empty\n")
        # junit_skip shape: tests=0 with a skipped testcase — must stay SKIP,
        # not trip the zero-tests guard.
        _write_suite(out, "hardhat", tests=0, skipped=1, rc=0)
        r = _run_verdict(out, known)
        assert r.returncode == 0
        assert "SKIP" in r.stdout

    def test_real_failures_still_reported(self, tmp_path):
        out = tmp_path / "out"
        known = tmp_path / "known.txt"
        known.write_text("# empty\n")
        _write_suite(out, "required", tests=5, failures=2, rc=1)
        r = _run_verdict(out, known)
        assert r.returncode == 1
        assert "NEW-RED" in r.stdout
