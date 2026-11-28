"""#3256 — governance repo-hygiene pins.

The audit found four drift items, all now fixed; these pins keep them fixed:

- ``aitbc-governance-wrapper.py`` was unreferenced and put ``apps/governance``
  (not ``src``) on ``sys.path`` — deleted;
- ``examples/main.py`` was an unrelated "Production Compliance Service" that
  auto-approved every KYC after 2 s — deleted with the whole ``examples/`` dir;
- ``aitbc-governance.service`` carried the hardening block and
  ``ReadWritePaths`` twice — deduplicated;
- ``alembic.ini`` carried a credential-shaped default URL — now the generic
  ``driver://user:pass@localhost/dbname`` placeholder (env.py overrides it
  anyway via ``config.set_main_option``);
- ``README.md`` claimed hub-only / 7 source files — the service runs on all
  five hosts and ``src/`` holds 14 modules.
"""

from __future__ import annotations

import re
from pathlib import Path

APP = Path(__file__).resolve().parents[1]


def test_wrapper_deleted() -> None:
    assert not (APP / "aitbc-governance-wrapper.py").exists()


def test_examples_dir_deleted() -> None:
    """The auto-approving KYC demo must not creep back into the service tree."""
    assert not (APP / "examples").exists()


def test_unit_file_has_no_duplicated_directives() -> None:
    text = (APP / "aitbc-governance.service").read_text(encoding="utf-8")
    for directive in ("ReadWritePaths=", "ProtectSystem=", "PrivateTmp=", "NoNewPrivileges="):
        assert text.count(directive) == 1, f"{directive} appears {text.count(directive)}x in the unit"
    assert text.count("# AITBC security hardening") == 1
    assert "# Security hardening (v0.5.0)\n# Security hardening" not in text


def test_alembic_ini_url_is_placeholder() -> None:
    ini = (APP / "alembic.ini").read_text(encoding="utf-8")
    match = re.search(r"^sqlalchemy\.url\s*=\s*(\S+)", ini, re.MULTILINE)
    assert match, "alembic.ini has no sqlalchemy.url"
    url = match.group(1)
    assert url == "driver://user:pass@localhost/dbname", f"credential-shaped default URL: {url}"


def test_readme_matches_deployed_reality() -> None:
    readme = (APP / "README.md").read_text(encoding="utf-8")
    assert re.search(r"## Node Type\n\nall\n", readme), "governance runs on all five hosts"
    src_files = len(list((APP / "src").rglob("*.py")))
    assert f"`src/` directory with {src_files} Python file(s)" in readme
