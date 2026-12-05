"""#4141: every shipped plugin in ``plugins/`` must load through PluginManager.

Every other plugin test builds its own file in ``tmp_path``, so a change to
``BrandSettings``, ``Role`` or the loader that broke ``plugins/hermes.py`` or
``plugins/whitelabel_demo.py`` was only caught by the manual scenario-43 play.
This parametrizes over the real directory — a new shipped plugin is covered
automatically.
"""

from __future__ import annotations

import pathlib

import pytest

from aitbc_agent_core.branding import BrandSettings
from aitbc_agent_core.plugins import PluginManager
from aitbc_agent_core.roles import Role

REPO_ROOT = pathlib.Path(__file__).resolve().parents[4]
PLUGINS_DIR = REPO_ROOT / "plugins"


def _shipped_plugin_names() -> list[str]:
    return sorted(p.stem for p in PLUGINS_DIR.glob("*.py") if p.stem != "__init__")


@pytest.mark.parametrize("name", _shipped_plugin_names())
def test_shipped_plugin_loads(name: str) -> None:
    loaded = PluginManager(PLUGINS_DIR).load(name)

    assert isinstance(loaded.brand, BrandSettings)
    for field in (
        "name",
        "token_symbol",
        "token_name",
        "network_name",
        "dao_name",
        "wallet_name",
        "explorer_name",
    ):
        assert getattr(loaded.brand, field), f"{name}: brand.{field} is empty"

    # The role map must cover the whole contract — a partial map silently
    # drops a participant role.
    assert set(loaded.roles) == set(Role)

    assert isinstance(loaded.identity_method, str) and loaded.identity_method

    # token_symbol doubles as the payment-currency symbol; #4138 made the
    # active brand's symbol settleable by construction, so it must at least
    # be a well-formed uppercase ticker.
    symbol = loaded.brand.token_symbol
    assert symbol == symbol.upper() and symbol.replace("_", "").isalnum()
