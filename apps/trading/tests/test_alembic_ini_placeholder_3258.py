"""#3258 — trading alembic.ini must not carry a credential-shaped default URL.

The file was a byte-identical copy of apps/governance/alembic.ini: its
default ``sqlalchemy.url`` named the governance PostgreSQL user and
database with a literal password inline — in a repo mirrored publicly on
GitHub. env.py overrides the value via ``config.set_main_option`` at run
time, so the ini default only needs to be empty or a credential-free
placeholder (the apps/edge and apps/gpu convention).
"""

from __future__ import annotations

import re
from pathlib import Path

INI = Path(__file__).resolve().parents[1] / "alembic.ini"


def test_alembic_ini_url_is_empty_or_placeholder() -> None:
    ini = INI.read_text(encoding="utf-8")
    match = re.search(r"^sqlalchemy\.url[ \t]*=[ \t]*([^\n]*)", ini, re.MULTILINE)
    assert match, "alembic.ini has no sqlalchemy.url line"
    url = match.group(1).strip().split("#", 1)[0].strip()
    assert not url or url == "driver://user:pass@localhost/dbname", f"credential-shaped default URL in alembic.ini: {url}"
