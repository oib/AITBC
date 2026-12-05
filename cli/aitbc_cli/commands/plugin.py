"""Plugin scaffolding and discovery commands (v0.16.2 §B4)."""

from __future__ import annotations

import json
import os
import re
from dataclasses import asdict
from pathlib import Path

import click

from aitbc_agent_core.plugins import PluginManager

from ..utils import output, success
from ..utils.error_handling import abort

_PLUGIN_NAME_RE = re.compile(r"[A-Za-z0-9_-]+")


def _py_str(value: str) -> str:
    """Return ``value`` as a Python string literal (JSON escaping is valid Python)."""
    return json.dumps(value)


def _plugins_dir() -> Path:
    """The directory ``plugin list``/``load``/``brand`` read (#4139).

    ``PluginManager`` is the single source of truth — env override,
    ``/opt/aitbc/plugins`` default, expanduser+resolve — so ``create``
    scaffolds where the loader will actually look.
    """
    return PluginManager().plugins_dir


@click.group(
    epilog="""Examples:

  aitbc plugin create --name mybrand

  aitbc plugin list"""
)
def plugin():
    """Scaffold, list, and load AITBC white-label brand plugins."""
    pass


@plugin.command(
    "create",
    epilog="""Examples:

  aitbc plugin create --name mybrand

  aitbc plugin create --name mybrand --output /tmp/plugins""",
)
@click.option("--type", "plugin_type", default="brand", help="Plugin type (metadata only)")
@click.option("--name", required=True, help="Plugin name")
@click.option(
    "--output",
    "output_dir",
    default=None,
    help="Output directory (default: the PluginManager plugins dir — AITBC_PLUGINS_DIR or /opt/aitbc/plugins)",
)
@click.pass_context
def create_plugin(ctx, plugin_type: str, name: str, output_dir: str | None):
    """Create a brand plugin skeleton that PluginManager can load."""
    if not _PLUGIN_NAME_RE.fullmatch(name):
        abort(ctx, f"Invalid plugin name {name!r}: use only letters, digits, '-' and '_'")
    # #4139: the old default "." wrote the skeleton into the caller's CWD
    # while list/load read the plugins dir — the plugin it just made could
    # not be found. Default to the directory the loader reads; an explicit
    # --output is still honoured relative to the CWD.
    out_dir = Path(output_dir) if output_dir else _plugins_dir()
    out_dir.mkdir(parents=True, exist_ok=True)

    plugin_file = out_dir / f"{name}.py"
    plugin_file.write_text(
        f'''"""{name} white-label brand plugin for AITBC."""

from aitbc_agent_core.branding import BrandSettings

brand = BrandSettings(
    name={_py_str(name.title())},
    token_symbol={_py_str(name.upper()[:4])},
    token_name={_py_str(name.title() + " Token")},
    network_name={_py_str(name.title() + " Network")},
    dao_name={_py_str(name.title() + " DAO")},
    wallet_name={_py_str(name.title() + " Wallet")},
    explorer_name={_py_str(name.title() + " Explorer")},
)

roles = {{
    "Provider": "{name}-provider",
    "Consumer": "{name}-consumer",
    "Validator": "{name}-validator",
    "Arbiter": "{name}-arbiter",
}}

identity_method = "did:{name}"
''',
        encoding="utf-8",
    )

    manifest = {
        "name": name,
        "version": "0.1.0",
        "type": plugin_type,
        "entry_point": f"{name}.py",
        "hooks": ["onBrandDiscovery", "onNegotiationStart", "onProofGeneration", "onVerificationSuccess"],
        "config": {},
    }
    manifest_path = out_dir / f"{name}-manifest.json"
    with open(manifest_path, "w", encoding="utf-8") as f:
        json.dump(manifest, f, indent=2)

    load_command = f"aitbc plugin load --name {name}"
    if ctx.obj.get("output") == "table":
        success(f"Plugin '{name}' created at {plugin_file} — load it with: {load_command}")
    output(
        {
            "plugin_path": str(plugin_file),
            "manifest_path": str(manifest_path),
            "manifest": manifest,
            "load_command": load_command,
        },
        ctx.obj.get("output", "table"),
    )


@plugin.command(
    "list",
    epilog="""Examples:

  aitbc plugin list

  aitbc plugin list --plugins-dir /opt/aitbc/plugins""",
)
@click.option(
    "--plugins-dir",
    default=None,
    envvar="AITBC_PLUGINS_DIR",
    help="Directory containing .py brand plugins",
)
@click.pass_context
def list_plugins(ctx, plugins_dir: str | None):
    """List all available brand plugins in the plugin directory."""
    pm = PluginManager(plugins_dir or os.getenv("AITBC_PLUGINS_DIR", "/opt/aitbc/plugins"))
    names = pm.list_plugins()
    output({"plugins_dir": str(pm.plugins_dir), "plugins": names}, ctx.obj.get("output_format", "table"))


@plugin.command(
    "load",
    epilog="""Examples:

  aitbc plugin load --name mybrand

  aitbc plugin load --name mybrand --plugins-dir /opt/aitbc/plugins""",
)
@click.option("--name", "name", required=True, help="Plugin name.")
@click.option(
    "--plugins-dir",
    default=None,
    envvar="AITBC_PLUGINS_DIR",
    help="Directory containing .py brand plugins",
)
@click.pass_context
def load_plugin(ctx, name: str, plugins_dir: str | None):
    """Load and display a brand plugin by name."""
    pm = PluginManager(plugins_dir or os.getenv("AITBC_PLUGINS_DIR", "/opt/aitbc/plugins"))
    try:
        loaded = pm.load(name)
    except (OSError, ValueError, TypeError, ImportError, SyntaxError) as e:
        # #4140: a missing plugin, a traversal name, or a plugin file that
        # fails to import/parse used to surface as a raw Python traceback —
        # the same class #428 fixed for `brand show`. Report it as a clean
        # CLI error naming the exception; other plugin-code failures still
        # traceback (a plugin bug is worth the detail).
        abort(ctx, f"Failed to load plugin {name!r}: {type(e).__name__}: {e}")
    result = {
        "name": loaded.name,
        "identity_method": loaded.identity_method,
        "brand": asdict(loaded.brand),
        "roles": {role.value: address for role, address in loaded.roles.items()},
    }
    output(result, ctx.obj.get("output_format", "table"), title=f"Plugin {name}")
