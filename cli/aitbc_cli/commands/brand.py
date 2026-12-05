"""Brand and white-label commands for AITBC CLI."""

from __future__ import annotations

import os
from dataclasses import is_dataclass
from pathlib import Path
from typing import Any

import click

BrandSettings: Any
PluginManager: Any
try:
    from aitbc_agent_core.branding import BrandSettings
    from aitbc_agent_core.plugins import PluginManager
except ModuleNotFoundError:
    BrandSettings = None
    PluginManager = None

from ..utils import output

_DEFAULT_PLUGINS_DIR = "/opt/aitbc/plugins"
_DEFAULT_BRAND = {
    "name": "AITBC",
    "token_symbol": "AITBC",
    "token_name": "AITBC Token",
    "network_name": "AITBC Network",
    "dao_name": "AITBC DAO",
    "wallet_name": "AITBC Wallet",
    "explorer_name": "AITBC Explorer",
}


def _fallback_brand_from_env() -> dict[str, str]:
    return {field: os.getenv(f"AITBC_BRAND_{field.upper()}", default) for field, default in _DEFAULT_BRAND.items()}


def _brand_data(brand_value: Any) -> dict[str, Any]:
    if is_dataclass(brand_value):
        return {field: getattr(brand_value, field) for field in _DEFAULT_BRAND}
    return dict(brand_value)


def _get_brand() -> Any:
    active = os.getenv("AITBC_ACTIVE_PLUGIN")
    if active:
        if PluginManager is None:
            raise click.ClickException(
                "Brand plugins require the optional aitbc-agent-core package; unset AITBC_ACTIVE_PLUGIN or install it."
            )
        plugins_dir = os.getenv("AITBC_PLUGINS_DIR", _DEFAULT_PLUGINS_DIR)
        try:
            return PluginManager(plugins_dir).load(active).brand
        except FileNotFoundError as exc:
            raise click.ClickException(
                f"Plugin '{active}' not found in {plugins_dir}. Create it with: aitbc plugin create --name {active}"
            ) from exc
    if BrandSettings is not None:
        return BrandSettings.from_env()
    return _fallback_brand_from_env()


def _list_plugin_names(plugins_dir: Path) -> list[str]:
    if not plugins_dir.is_dir():
        return []
    return sorted(path.stem for path in plugins_dir.iterdir() if path.suffix == ".py" and not path.stem.startswith(("_", "~")))


@click.group(
    epilog="""Examples:

  aitbc brand show

  aitbc brand list"""
)
def brand():
    """Show and manage white-label brand settings and plugins."""
    pass


@brand.command(
    name="show",
    epilog="""Examples:

  aitbc brand show

  aitbc brand show --output json""",
)
@click.pass_context
def show_brand(ctx):
    """Display the active brand configuration from the environment or plugin."""
    b = _get_brand()
    result = {
        "source": os.getenv("AITBC_ACTIVE_PLUGIN", "environment/defaults"),
        **_brand_data(b),
    }
    output(result, ctx.obj.get("output_format", "table"), title="Brand")


@brand.command(
    name="list",
    epilog="""Examples:

  aitbc brand list

  aitbc brand list --output json""",
)
@click.pass_context
def list_plugins(ctx):
    """List available brand plugins in the configured plugin directory."""
    configured = os.getenv("AITBC_PLUGINS_DIR", _DEFAULT_PLUGINS_DIR)
    if PluginManager is not None:
        pm = PluginManager(configured)
        names = pm.list_plugins()
        plugins_dir = pm.plugins_dir
    else:
        plugins_dir = Path(configured).expanduser().resolve()
        names = _list_plugin_names(plugins_dir)
    result = {"plugins_dir": str(plugins_dir), "plugins": names}
    output(result, ctx.obj.get("output_format", "table"), title="Brand Plugins")
