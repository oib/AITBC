"""AUDIT-PL-PLUGIN-CREATE-WRITES-CWD-AND-HINT-FAILS-1 (#4139).

``aitbc plugin create --name x`` used to default ``--output`` to ``.`` —
the skeleton landed in the caller's CWD while ``plugin list``/``load``
and ``brand show`` read the PluginManager directory
(``AITBC_PLUGINS_DIR`` or ``/opt/aitbc/plugins``), so the plugin it just
made could not be found. The default is now the loader's directory, the
success output names the load command, and the ``brand show`` missing-
plugin hint uses the real ``--name`` flag.
"""

import json
import re
from typing import Any, cast

from click.testing import CliRunner

from aitbc_cli.commands.brand import brand
from aitbc_cli.commands.plugin import plugin


def _parse_json_output(output: str) -> dict[Any, Any]:
    match = re.search(r"\{.*\}", output, re.DOTALL)
    if not match:
        raise ValueError(f"No JSON object in output: {output!r}")
    return cast(dict[Any, Any], json.loads(match.group(0)))


def test_create_defaults_to_plugins_dir(tmp_path, monkeypatch):
    """No --output: the skeleton lands where list/load look, not the CWD."""
    plugins_dir = tmp_path / "plugins"
    plugins_dir.mkdir()
    monkeypatch.setenv("AITBC_PLUGINS_DIR", str(plugins_dir))
    monkeypatch.chdir(tmp_path)  # CWD holds nothing plugin-related

    result = CliRunner().invoke(plugin, ["create", "--name", "scaffolded"], obj={"output": "json"})
    assert result.exit_code == 0, result.output
    data = _parse_json_output(result.output)

    assert (plugins_dir / "scaffolded.py").exists()
    assert (plugins_dir / "scaffolded-manifest.json").exists()
    assert not (tmp_path / "scaffolded.py").exists()
    assert data["load_command"] == "aitbc plugin load --name scaffolded"

    # The plugin it just made is immediately discoverable and loadable.
    listed = CliRunner().invoke(plugin, ["list"], obj={"output": "json"})
    assert "scaffolded" in _parse_json_output(listed.output)["plugins"]
    loaded = CliRunner().invoke(plugin, ["load", "--name", "scaffolded"], obj={"output": "json"})
    assert loaded.exit_code == 0, loaded.output
    assert _parse_json_output(loaded.output)["name"] == "scaffolded"


def test_create_explicit_output_still_wins(tmp_path, monkeypatch):
    """An explicit --output is honoured relative to the CWD, not the plugins dir."""
    plugins_dir = tmp_path / "plugins"
    plugins_dir.mkdir()
    monkeypatch.setenv("AITBC_PLUGINS_DIR", str(plugins_dir))
    elsewhere = tmp_path / "elsewhere"

    result = CliRunner().invoke(
        plugin,
        ["create", "--name", "custom", "--output", str(elsewhere)],
        obj={"output": "table"},
    )
    assert result.exit_code == 0, result.output
    assert (elsewhere / "custom.py").exists()
    assert not (plugins_dir / "custom.py").exists()
    assert "aitbc plugin load --name custom" in result.output


def test_brand_show_hint_uses_name_flag(tmp_path, monkeypatch):
    """The missing-plugin hint must be a runnable command."""
    monkeypatch.setenv("AITBC_PLUGINS_DIR", str(tmp_path))
    monkeypatch.setenv("AITBC_ACTIVE_PLUGIN", "nosuch")
    result = CliRunner().invoke(brand, ["show"], obj={"output_format": "table"})
    assert result.exit_code != 0
    assert "aitbc plugin create --name nosuch" in result.output
