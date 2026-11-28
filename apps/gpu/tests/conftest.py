"""Conftest for the GPU service tests — builds the schema this suite needs.

The database itself is already a throwaway: the repo-root conftest points `AITBC_DATA_DIR` at
a temporary directory, so `gpu_service.storage` resolves to a file under it rather than to
`/var/lib/aitbc/data/gpu_service.db`, which is what the suite ran against until V23-73.

It still has no *tables*, though. `init_db()` no longer creates them — the
unit's ``ExecStartPre`` runs ``alembic upgrade head`` and the baseline revision
``create_all``s every ``gpu_metadata`` table (#3230) — so the fixture drives the
same migration a deployed node runs rather than a parallel schema path.
"""

import os
import subprocess
import sys
from pathlib import Path

import pytest

# V23-74: the deployed node may set DATABASE_URL/DB_TYPE to point at a live database.
# Pop them so the test suite builds its own throwaway SQLite+aiosqlite database.
os.environ.pop("DATABASE_URL", None)
os.environ.pop("DB_TYPE", None)

_SRC = str(Path(__file__).resolve().parent.parent / "src")
if _SRC not in sys.path:
    sys.path.insert(0, _SRC)


@pytest.fixture(scope="session", autouse=True)
def _test_database():
    """Build this service's schema via Alembic — ``init_db`` no longer does (#3230)."""
    gpu_root = Path(__file__).resolve().parent.parent
    repo_root = gpu_root.parent.parent
    pythonpath = [str(gpu_root / "src"), str(repo_root)]
    pythonpath += [str(d) for d in sorted((repo_root / "packages" / "py").glob("*/src"))]
    env = os.environ.copy()
    env["PYTHONPATH"] = ":".join(pythonpath)
    result = subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        cwd=gpu_root,
        env=env,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, (
        f"alembic upgrade head failed (exit {result.returncode}):\nSTDOUT:\n{result.stdout}\nSTDERR:\n{result.stderr}"
    )
