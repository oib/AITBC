"""#3205: CI helper scripts must not use predictable /tmp paths for files
that get executed or consumed across a trust boundary.

``setup-job-logging.sh`` exported ``BASH_ENV=/tmp/aitbc-ci-log-<run>-<job>.env``
— a guessable path whose contents every later bash step sources; another
local user pre-creating it gets code execution inside the CI job. The env
file must come from ``mktemp`` in a private directory.

``run-suite-manual.sh`` shipped the git bundle to the fixed remote path
``/tmp/aitbc-ci-<sha>.bundle`` — pre-creatable or swappable between ``scp``
and ``git clone`` on a shared runner. The remote name must come from a
remote ``mktemp``.
"""

import re
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
LOGGING = REPO / "scripts" / "ci" / "setup-job-logging.sh"
MANUAL = REPO / "scripts" / "ci" / "run-suite-manual.sh"


def _code(path: Path) -> str:
    return "\n".join(line.split("#", 1)[0] for line in path.read_text().splitlines())


def test_bash_env_file_comes_from_mktemp():
    code = _code(LOGGING)
    assert re.search(r"ENV_FILE=\"\$\(mktemp ", code), "BASH_ENV target must be an mktemp-created file, not a fixed /tmp name"
    assert "aitbc-ci-log-${RUN_ID}" not in code


def test_bash_env_dir_is_private_or_runner_temp():
    code = _code(LOGGING)
    assert "RUNNER_TEMP" in code or "AITBC_CI_LOG_ENV_DIR" in code


def test_remote_bundle_path_comes_from_remote_mktemp():
    code = _code(MANUAL)
    assert re.search(r"BUNDLE_REMOTE=\"\$\(ssh [^\n]*mktemp", code), (
        "the remote bundle path must be allocated by mktemp on the runner"
    )
    assert not re.search(r'BUNDLE_REMOTE="/tmp/aitbc-ci-\$SHA', code)


def test_no_predictable_bundle_cleanup_left():
    code = _code(MANUAL)
    assert "/tmp/aitbc-ci-$SHA.bundle" not in code
