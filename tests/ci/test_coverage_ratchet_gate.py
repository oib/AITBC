"""#3197 — the coverage ratchet must FAIL on unfloored money/consensus files
and on stale floors, not just warn."""

import json
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
GATE = REPO_ROOT / "scripts" / "ci" / "coverage_ratchet_gate.py"


def _report(tmp_path: Path, files: dict[str, float]) -> Path:
    report = {
        "files": {path: {"summary": {"percent_covered": pct}} for path, pct in files.items()},
        "totals": {"percent_covered": 0.0},
    }
    out = tmp_path / "coverage.json"
    out.write_text(json.dumps(report))
    return out


def _baseline(tmp_path: Path, rows: list[tuple[int, str]]) -> Path:
    out = tmp_path / "coverage-baseline.txt"
    out.write_text("".join(f"{floor:3d} {path}\n" for floor, path in rows))
    return out


def _run(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(GATE), *args],
        capture_output=True,
        text=True,
        check=False,
    )


def _check(tmp_path: Path, files, rows, scope=None):
    if scope is None:
        scope = ["apps/x/consensus/"]
    report = _report(tmp_path, files)
    baseline = _baseline(tmp_path, rows)
    args = [
        "--report",
        str(report),
        "--baseline",
        str(baseline),
    ]
    for prefix in scope:
        args += ["--scope-prefix", prefix]
    return _run(*args)


def test_floored_file_at_floor_passes(tmp_path):
    proc = _check(
        tmp_path,
        {"apps/x/consensus/a.py": 80.0},
        [(80, "apps/x/consensus/a.py")],
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr


def test_coverage_regression_fails(tmp_path):
    proc = _check(
        tmp_path,
        {"apps/x/consensus/a.py": 79.9},
        [(80, "apps/x/consensus/a.py")],
    )
    assert proc.returncode == 1
    assert "coverage regression" in proc.stdout


def test_stale_floor_fails(tmp_path):
    """A floor whose file vanished used to only print STALE — now it fails."""
    proc = _check(
        tmp_path,
        {"apps/x/consensus/a.py": 90.0},
        [
            (80, "apps/x/consensus/a.py"),
            (50, "apps/x/consensus/gone.py"),
        ],
    )
    assert proc.returncode == 1
    assert "STALE floor apps/x/consensus/gone.py" in proc.stdout


def test_unfloored_money_consensus_file_fails(tmp_path):
    """The #3197 defect: a measured split module with no floor must fail."""
    proc = _check(
        tmp_path,
        {
            "apps/x/consensus/a.py": 80.0,
            "apps/x/consensus/new_split.py": 42.5,
        },
        [(80, "apps/x/consensus/a.py")],
    )
    assert proc.returncode == 1
    assert "no coverage floor" in proc.stdout
    assert "new_split.py" in proc.stdout


def test_unfloored_file_outside_scope_only_warns(tmp_path):
    proc = _check(
        tmp_path,
        {
            "apps/x/consensus/a.py": 80.0,
            "apps/other/src/unrelated.py": 10.0,
        },
        [(80, "apps/x/consensus/a.py")],
        scope=["apps/x/consensus/"],
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "WARNING" in proc.stdout
    assert "unrelated.py" in proc.stdout


def test_exact_file_scope_entry_does_not_prefix_match(tmp_path):
    """`contracts/escrow.py` as a scope entry must not claim escrow_txn.py."""
    proc = _check(
        tmp_path,
        {
            "apps/b/src/aitbc_chain/contracts/escrow.py": 90.0,
            "apps/b/src/aitbc_chain/contracts/escrow_txn.py": 5.0,
        },
        [(90, "apps/b/src/aitbc_chain/contracts/escrow.py")],
        scope=["apps/b/src/aitbc_chain/contracts/escrow.py"],
    )
    # escrow_txn.py is measured but outside the exact-file scope -> warn only
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "WARNING" in proc.stdout


def test_improvement_still_passes_and_suggests_update(tmp_path):
    proc = _check(
        tmp_path,
        {"apps/x/consensus/a.py": 95.0},
        [(80, "apps/x/consensus/a.py")],
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "coverage improvement" in proc.stdout


def test_update_regenerates_floors_rounded_down(tmp_path):
    report = _report(
        tmp_path,
        {
            "apps/x/consensus/a.py": 87.9,
            "apps/x/consensus/b.py": 100.0,
        },
    )
    baseline = tmp_path / "coverage-baseline.txt"
    proc = _run("--report", str(report), "--baseline", str(baseline), "--update")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    text = baseline.read_text()
    assert " 87 apps/x/consensus/a.py" in text
    assert "100 apps/x/consensus/b.py" in text
