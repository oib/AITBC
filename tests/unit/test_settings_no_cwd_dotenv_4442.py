"""#4442 — no production settings class may read a CWD-relative ``.env``.

``pydantic SettingsConfigDict(env_file=".env")`` resolves against the
process working directory. The systemd units' ``WorkingDirectory`` sits
inside the checkout and ``*.env`` is gitignored, so a stray ``.env``
there would silently configure the service while ``git status`` shows
nothing — the same defect class #3271 removed from ``DatabaseConfig``.

Production config arrives via systemd ``EnvironmentFile=`` pointing at
``/etc/aitbc/*.env``; the settings classes must not consult the CWD.
Explicit, absolute env-file paths (``_CHAIN_ENV_FILES``, ``ENV_FILE``)
are fine — only the bare ``".env"`` literal is banned.
"""

from __future__ import annotations

import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]

SCAN_ROOTS = [
    REPO_ROOT / "apps",
    REPO_ROOT / "packages",
    REPO_ROOT / "aitbc",
    REPO_ROOT / "cli",
]

# env_file=".env" or env_file='.env' — the CWD-relative literal only.
_CWD_DOTENV = re.compile(r"""env_file\s*=\s*["']\.env["']""")


def _production_py_files() -> list[Path]:
    files: list[Path] = []
    for root in SCAN_ROOTS:
        for path in root.rglob("*.py"):
            parts = path.relative_to(REPO_ROOT).parts
            if "tests" in parts or "test" in path.name:
                continue
            files.append(path)
    return files


def test_no_cwd_relative_dotenv_env_file() -> None:
    offenders = [str(path.relative_to(REPO_ROOT)) for path in _production_py_files() if _CWD_DOTENV.search(path.read_text())]
    assert not offenders, (
        "CWD-relative env_file='.env' found in production settings — config must "
        "arrive via systemd EnvironmentFile (/etc/aitbc/*.env) or an explicit "
        "absolute path; a stray checkout .env is invisible to git status: " + ", ".join(offenders)
    )
