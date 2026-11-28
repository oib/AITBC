"""#3207: scripts/dev/setup.sh must install the dev toolchain for real.

The old fallback ran ``pip install -e ".[dev]" 2>/dev/null || pip install -e .``
— pyproject has no ``[project.optional-dependencies] dev`` extra (dev tools
are a poetry group), so the first command always failed, its stderr was
discarded, and the fallback installed runtime deps only. The dev env ended
up with no pytest/ruff/mypy and nobody could see why.
"""

import re
from pathlib import Path

SETUP = Path(__file__).resolve().parents[2] / "scripts" / "dev" / "setup.sh"


def _code():
    return "\n".join(line.split("#", 1)[0] for line in SETUP.read_text().splitlines())


def test_no_nonexistent_dev_extra():
    assert not re.search(r'pip install [^\n]*"\.\[dev\]"', _code()), "pyproject has no [dev] extra — this always fails"


def test_dev_requirements_export_is_installed():
    assert re.search(r"pip install -r requirements-dev\.txt", _code())


def test_pip_install_errors_are_not_discarded():
    for i, line in enumerate(SETUP.read_text().splitlines(), 1):
        code = line.split("#", 1)[0]
        if "pip install" in code:
            assert "2>/dev/null" not in code, f"{SETUP.name}:{i}: {line.strip()}"
