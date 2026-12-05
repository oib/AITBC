"""#4138 — the active brand's token_symbol must be a settleable payment currency.

Both shipped brand plugins (``plugins/hermes.py`` → HMS,
``plugins/whitelabel_demo.py`` → DEMO) and every ``aitbc plugin create``
skeleton set a ``token_symbol`` that the hard-coded
``ALLOWED_PAYMENT_CURRENCIES`` lacked. With one active, ``JobCreate``
defaulted ``payment_currency`` to the brand symbol and refused every
priced job at submit, while ``JobPaymentCreate`` accepted that same symbol
only when it was omitted (pydantic does not validate field defaults).

These tests spawn a fresh interpreter per shipped plugin because the
schemas module resolves the active brand once at import time.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
PLUGINS_DIR = REPO_ROOT / "plugins"
COORDINATOR_SRC = REPO_ROOT / "apps" / "coordinator-api" / "src"

SHIPPED_PLUGINS = ["hermes", "whitelabel_demo"]

_PROBE = """
import os
import sys
from decimal import Decimal

sys.path.insert(0, os.environ["COORDINATOR_SRC"])

from coordinator_api import schemas

symbol = schemas.brand_symbol
assert symbol == os.environ["EXPECT_SYMBOL"], (symbol, os.environ["EXPECT_SYMBOL"])
settleable = getattr(schemas, "SETTLEABLE_PAYMENT_CURRENCIES", None)
if settleable is not None:
    assert symbol.upper() in settleable

# A priced job that omits payment_currency defaults to the brand symbol and
# must validate — this is the submit path that used to 422 every job.
job = schemas.JobCreate(payload={"prompt": "hi"}, payment_amount=Decimal("1"))
assert job.payment_currency.upper() == symbol.upper()

# The payment schema's currency default (the brand symbol) must itself be
# settleable, not merely skipped because defaults go unvalidated.
payment = schemas.JobPaymentCreate(job_id="job-1", amount=Decimal("1"))
assert payment.currency.upper() == symbol.upper()

# An explicitly-named unpayable currency is still refused on both paths.
for bad in ("NOT_A_COIN",):
    try:
        schemas.JobCreate(payload={}, payment_amount=Decimal("1"), payment_currency=bad)
    except Exception:
        pass
    else:
        raise AssertionError("JobCreate accepted unpayable currency")
    try:
        schemas.JobPaymentCreate(job_id="job-1", amount=Decimal("1"), currency=bad)
    except Exception:
        pass
    else:
        raise AssertionError("JobPaymentCreate accepted unpayable currency")

print("OK", symbol)
"""


def _expected_symbol(plugin: str | None) -> str:
    if plugin is None:
        return "AITBC"
    namespace: dict[str, object] = {}
    # Parse the shipped plugin's brand without executing coordinator imports —
    # the file only needs aitbc_agent_core.branding, which is installed.
    code = (PLUGINS_DIR / f"{plugin}.py").read_text()
    exec(compile(code, str(PLUGINS_DIR / f"{plugin}.py"), "exec"), namespace)
    brand = namespace["brand"]
    return str(brand.token_symbol)


@pytest.mark.parametrize("plugin", [None, *SHIPPED_PLUGINS])
def test_active_brand_symbol_is_settleable(plugin):
    env = os.environ.copy()
    env["COORDINATOR_SRC"] = str(COORDINATOR_SRC)
    env["PYTHONPATH"] = os.pathsep.join(p for p in (str(COORDINATOR_SRC), env.get("PYTHONPATH", "")) if p)
    env["EXPECT_SYMBOL"] = _expected_symbol(plugin)
    if plugin is None:
        env.pop("AITBC_ACTIVE_PLUGIN", None)
    else:
        env["AITBC_ACTIVE_PLUGIN"] = plugin
        env["AITBC_PLUGINS_DIR"] = str(PLUGINS_DIR)

    result = subprocess.run(
        [sys.executable, "-c", _PROBE],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, f"plugin={plugin}\nstdout:\n{result.stdout}\nstderr:\n{result.stderr}"
    assert result.stdout.strip().endswith(f"OK {env['EXPECT_SYMBOL']}")
