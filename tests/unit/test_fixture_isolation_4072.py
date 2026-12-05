"""#4072 pin: suite fixtures must not leak process-global state.

- ``apps/agent-coordinator`` set ``AITBC_OUTBOUND_URL_ALLOWED_TARGETS``
  process-wide at conftest import — every later ``url_safety`` check in
  the run saw localhost as allowlisted. A probe test now runs in the same
  pytest process after the suite's own tests and asserts the variable is
  clean. Pre-fix it fails; the fixture-scoped monkeypatch keeps it clean.

- ``apps/coordinator-api`` registered a class-level ``Engine`` "connect"
  listener rewriting every sqlite connection's pragmas process-wide. It
  was a redundant duplicate of the repo-root ``install_connect_wrapper``
  (#3922) and is deleted; the pin asserts no process-wide Engine hook can
  come back through that conftest.

(One subprocess per suite: pytest cannot load two ``tests/``-dir
conftests into a single process anyway — the ``ImportPathMismatchError``
is exactly why these leaks were invisible to a naive combined run.)
"""

from __future__ import annotations

import subprocess
import sys
import textwrap
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]

_PROBE = textwrap.dedent(
    """
    import os


    def test_probe_ssrf_allowlist_env_is_clean():
        assert "AITBC_OUTBOUND_URL_ALLOWED_TARGETS" not in os.environ
    """
)


def test_agent_coordinator_fixtures_do_not_leak(tmp_path):
    probe = tmp_path / "test_fixture_isolation_probe.py"
    probe.write_text(_PROBE)
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-q",
            "-p",
            "no:cacheprovider",
            "apps/agent-coordinator/tests/test_agent_endpoint_ssrf_1523.py",
            str(probe),
        ],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=600,
    )
    assert result.returncode == 0, (
        f"agent-coordinator combined run leaked global state (rc={result.returncode})\n"
        f"--- stdout ---\n{result.stdout[-4000:]}\n--- stderr ---\n{result.stderr[-2000:]}"
    )


def test_coordinator_api_conftest_has_no_process_wide_engine_hook():
    src = (REPO_ROOT / "apps/coordinator-api/tests/conftest.py").read_text()
    assert "listens_for(Engine" not in src, (
        "coordinator-api conftest re-registered a class-level Engine connect "
        "listener — sqlite pragmas must come only from the repo-root "
        "install_connect_wrapper (#3922), which is the sanctioned global mechanism"
    )
