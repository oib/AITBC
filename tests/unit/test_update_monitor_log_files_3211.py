"""#3211 — update.sh ensure_monitor_log_files must find monitor log paths in
the aitbc-ops checkout and in the ``${VAR:-/var/log/...}`` assignment form.

The function used to grep ``$AITBC_ROOT/scripts/monitoring/*.sh`` for
``LOG_FILE="/var/log/aitbc/..."`` — but the monitor scripts moved to the
aitbc-ops companion checkout and write ``LOG_FILE="${VAR:-/var/log/...}"``,
so the ownership fix it exists for never ran (flat root-owned logs under
/var/log/aitbc are appended by User=aitbc oneshot monitors).

These pins source update.sh (never main()), point AITBC_OPS_ROOT/AITBC_ROOT
at scratch trees, stub chown/chmod/install, and assert the discovered path
set. No real /var, /etc or git is touched.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
UPDATE_SH = REPO_ROOT / "scripts" / "deployment" / "update.sh"

# Stub the three mutating commands; each echoes its target path so the test
# can collect the discovered set regardless of the -f branch taken (the
# existence check reads the real fs — both branches are safe because the
# commands themselves are stubbed).
_RUN = """
chown() { echo "CHOWN $2"; }
chmod() { echo "CHMOD $2"; }
install() { echo "INSTALL ${@: -1}"; }
ensure_monitor_log_files
"""


def _tree(tmp_path: Path) -> tuple[Path, Path]:
    ops = tmp_path / "aitbc-ops"
    root = tmp_path / "aitbc"
    mon = ops / "scripts" / "monitoring"
    mon.mkdir(parents=True)
    (root / "scripts" / "monitoring").mkdir(parents=True)
    return ops, root


def _run(ops: Path, root: Path) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env["AITBC_OPS_ROOT"] = str(ops)
    env["AITBC_ROOT"] = str(root)
    script = f'source "{UPDATE_SH}"\n{_RUN}'
    return subprocess.run(["bash", "-c", script], env=env, capture_output=True, text=True, timeout=30, check=False)


def _paths(result: subprocess.CompletedProcess[str]) -> set[str]:
    return {line.split(None, 1)[1] for line in result.stdout.splitlines() if line.startswith(("CHOWN ", "INSTALL "))}


def test_finds_ops_checkout_logs_in_var_default_form(tmp_path: Path) -> None:
    ops, root = _tree(tmp_path)
    (ops / "scripts" / "monitoring" / "memory-monitor.sh").write_text(
        'LOG_FILE="${AITBC_MEMMON_LOG:-/var/log/aitbc/memory-monitor.log}"\n'
    )
    (ops / "scripts" / "monitoring" / "cache-monitor.sh").write_text(
        'LOG_FILE="${AITBC_CACHEMON_LOG:-/var/log/aitbc/cache-monitor.log}"\n'
    )
    result = _run(ops, root)
    assert result.returncode == 0, result.stderr
    assert _paths(result) == {
        "/var/log/aitbc/memory-monitor.log",
        "/var/log/aitbc/cache-monitor.log",
    }


def test_finds_service_and_python_log_literals(tmp_path: Path) -> None:
    """--alert-log ExecStart args and argparse defaults carry the same
    /var/log/aitbc literal — the old LOG_FILE= grep missed them too."""
    ops, root = _tree(tmp_path)
    (ops / "scripts" / "monitoring" / "aitbc-prometheus-watch.service").write_text(
        "ExecStart=/opt/aitbc/venv/bin/aitbc prometheus alerts --watch --alert-log /var/log/aitbc/alerts.log\n"
    )
    (ops / "scripts" / "monitoring" / "ntfy-alert-bridge.py").write_text(
        'ap.add_argument("--jsonl", default="/var/log/aitbc/ntfy-alerts.jsonl")\n'
    )
    result = _run(ops, root)
    assert result.returncode == 0, result.stderr
    assert _paths(result) == {
        "/var/log/aitbc/alerts.log",
        "/var/log/aitbc/ntfy-alerts.jsonl",
    }


def test_still_covers_product_repo_monitor_scripts(tmp_path: Path) -> None:
    ops, root = _tree(tmp_path)
    (root / "scripts" / "monitoring" / "health_check.sh").write_text('LOG_FILE="/var/log/aitbc/health-check.log"\n')
    result = _run(ops, root)
    assert result.returncode == 0, result.stderr
    assert _paths(result) == {"/var/log/aitbc/health-check.log"}


def test_ignores_non_aitbc_and_non_log_paths(tmp_path: Path) -> None:
    ops, root = _tree(tmp_path)
    (ops / "scripts" / "monitoring" / "mixed.sh").write_text(
        'LOG_FILE="/var/log/other/place.log"\nDOC="see /var/log/aitbc/ for details"\nSUBDIR="/var/log/aitbc/archive/old.log"\n'
    )
    result = _run(ops, root)
    assert result.returncode == 0, result.stderr
    # /var/log/aitbc/archive/old.log must not match: the regex stops at the
    # first path segment boundary rules — 'archive' has no log suffix, and
    # the full literal ends in .log only for real file paths. The bare
    # directory mention yields no match either.
    assert _paths(result) == set()
