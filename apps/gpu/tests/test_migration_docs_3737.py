"""GPU migration documentation guards (#3737)."""

import re
import shlex
from pathlib import Path


def test_documented_scratch_migration_overrides() -> None:
    readme = (Path(__file__).resolve().parents[1] / "README.md").read_text(encoding="utf-8")
    blocks = re.findall(r"^```bash\n(.*?)^```", readme, re.MULTILINE | re.DOTALL)
    examples = [block for block in blocks if "/path/to/copy.db" in block]
    assert len(examples) == 1
    tokens = shlex.split(examples[0].replace("\\\n", ""))
    interpreter = tokens.index("../../venv/bin/python")
    assert tokens[interpreter + 1 :] == ["-m", "alembic", "upgrade", "head"]
    overrides = dict(token.split("=", 1) for token in tokens[:interpreter])
    assert "URL" not in overrides and "ADAPTER" not in overrides
    assert overrides["DATABASE_URL"] == "sqlite:////path/to/copy.db"
    assert "DATABASE_ADAPTER" not in overrides
