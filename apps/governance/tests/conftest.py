"""Conftest for governance service tests — adds src to sys.path and isolates the database.

``storage.py`` builds its engine at import time, resolving ``governance_service.db`` under
``DATA_DIR``. That used to be the deployed machine's ``/var/lib/aitbc``, so running the suite
read and wrote the live database: an active ``aitbc-governance`` unit serves it, ``init_db()``
ran ``create_all`` against it, and any test creating a profile, proposal or vote left real
rows behind. It also made results depend on whatever schema that host happened to have, which
is what made ``test_get_governance_proposals`` fail with a 500 locally and pass in CI.

The repo-root conftest now points ``AITBC_DATA_DIR`` at a temporary directory, which moves
this service's database along with every other one (V23-73). What is left here is the ``DB_TYPE``
reset — the deployed unit may set it to ``postgresql``, and this suite is SQLite — and building
the schema, which nothing else does.
"""

import os
import sys
from pathlib import Path

import pytest

_SRC = str(Path(__file__).resolve().parent.parent / "src")
if _SRC not in sys.path:
    sys.path.insert(0, _SRC)

os.environ.pop("DB_TYPE", None)
os.environ.pop("DATABASE_URL", None)
# The write-surface API key (#1873) is exercised by
# test_service_key_auth.py, which flips the authenticator attrs per-test;
# the rest of the suite predates the perimeter and runs with it off.
os.environ.setdefault("GOVERNANCE_AUTH_ENABLED", "false")
# #4060: auth-off now requires the explicit second flag — the suite opts in.
os.environ.setdefault("GOVERNANCE_ALLOW_AUTH_DISABLED", "1")
# #3913: the production minimum voting window derives from
# voting_period_blocks * block_time_seconds (~6.75 days at bc-2 cadence) —
# fixtures across this suite propose hours/days-scale windows for speed and
# every one 400s. Pin a test floor that still rejects the bounds suite's
# seconds-long windows (test_voting_window_bounds_3246) while accepting the
# shortest legitimate fixture window (4h). `setdefault` keeps a deliberate
# override winning.
os.environ.setdefault("GOVERNANCE_MIN_VOTING_WINDOW_SECONDS", "3600")
# Same escape test_join.py uses: the suite fires far more than the 30/min
# write budget (#1873) from one testclient IP; the limiter itself is pinned
# by test_service_key_auth.py's dependency-level checks.
os.environ.setdefault("AITBC_ENABLE_RATE_LIMITING", "false")


@pytest.fixture
def test_database_path() -> Path:
    """Filesystem path of the throwaway database, for tests that seed rows directly."""
    from aitbc.constants import DATA_DIR

    return DATA_DIR / "data" / "governance_service.db"


@pytest.fixture(scope="session", autouse=True)
def _test_database():
    """Create this service's tables before the first test.

    ``init_db()`` runs in the FastAPI lifespan, which a bare ``TestClient(app)`` never
    triggers — the suite only ever had tables because it was pointed at a database
    someone else had already populated.
    """
    import asyncio

    from governance_service import storage

    asyncio.run(storage.init_db())
