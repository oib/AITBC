"""#3230 pin: GPU schema is Alembic-owned; startup must not create_all.

``init_db`` used to run ``gpu_metadata.create_all`` at lifespan start, and
the unit had no ``ExecStartPre`` alembic step at all — every restart built
alembic-owned tables outside migration tracking until update.sh's
run-migrations caught up, the pool-hub #3213 wedge pattern. The unit now
runs ``alembic upgrade head`` before the service (same idiom as
aitbc-edge.service), ``init_db`` only heals columns, and the baseline
revision ``0001a2b3c4d5`` ``create_all``s every ``gpu_metadata`` table
(``test_migrations.py`` pins that half).
"""

from __future__ import annotations

import inspect
import os
import re
import sqlite3
import subprocess
import sys
from pathlib import Path

GPU_ROOT = Path(__file__).resolve().parents[1]
REPO_ROOT = GPU_ROOT.parent.parent


def test_init_db_does_not_call_create_all() -> None:
    from gpu_service import storage

    source = inspect.getsource(storage.init_db)
    assert not re.search(r"create_all\s*\(", source), (
        "gpu init_db must not call gpu_metadata.create_all — schema is Alembic's job (#3230)"
    )


def test_gpu_unit_runs_alembic_before_start() -> None:
    unit = (GPU_ROOT / "aitbc-gpu.service").read_text()
    exec_start_pre = re.search(r"^ExecStartPre=(.*)$", unit, re.MULTILINE)
    assert exec_start_pre, "aitbc-gpu.service has no ExecStartPre"
    assert "alembic" in exec_start_pre.group(1) and "upgrade head" in exec_start_pre.group(1)
    # Ordering matters: migrations must precede the service process.
    assert unit.index("ExecStartPre=") < unit.index("ExecStart=")


def test_alembic_head_creates_every_model_table(tmp_path: Path) -> None:
    """Every gpu_metadata table must come from a migration, not create_all."""
    # (registers tables)
    from gpu_service.domain import gpu_market  # noqa: F401
    from gpu_service.domain.base import gpu_metadata

    env = os.environ.copy()
    env["DATABASE_URL"] = f"sqlite:///{tmp_path / 'schema_owner.db'}"
    env["PYTHONPATH"] = f"{GPU_ROOT / 'src'}:{REPO_ROOT}"
    result = subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        cwd=GPU_ROOT,
        env=env,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, f"alembic upgrade head failed:\nSTDOUT:\n{result.stdout}\nSTDERR:\n{result.stderr}"
    con = sqlite3.connect(f"file:{tmp_path / 'schema_owner.db'}?mode=ro", uri=True)
    try:
        tables = {row[0] for row in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    finally:
        con.close()
    missing = set(gpu_metadata.tables) - tables
    assert not missing, (
        f"model tables with no alembic revision (startup create_all would be "
        f"their only creator — the #3230 defect): {sorted(missing)}"
    )
