"""#3988 pins: brand commands remain usable when optional aitbc-agent-core is absent."""

from __future__ import annotations

import builtins
import importlib
import sys

from click.testing import CliRunner


def _import_brand_without_agent_core(monkeypatch):
    real_import = builtins.__import__

    def blocked_import(name, globals=None, locals=None, fromlist=(), level=0):
        if name == "aitbc_agent_core" or name.startswith("aitbc_agent_core."):
            raise ModuleNotFoundError("No module named 'aitbc_agent_core'", name="aitbc_agent_core")
        return real_import(name, globals, locals, fromlist, level)

    monkeypatch.delitem(sys.modules, "aitbc_cli.commands.brand", raising=False)
    monkeypatch.setattr(builtins, "__import__", blocked_import)
    return importlib.import_module("aitbc_cli.commands.brand")


def test_brand_show_and_list_import_cleanly_without_agent_core(monkeypatch, tmp_path):
    module = _import_brand_without_agent_core(monkeypatch)
    monkeypatch.delenv("AITBC_ACTIVE_PLUGIN", raising=False)
    plugins_dir = tmp_path / "plugins"
    plugins_dir.mkdir()
    (plugins_dir / "demo.py").write_text("# not executed by brand list\n")
    monkeypatch.setenv("AITBC_PLUGINS_DIR", str(plugins_dir))
    runner = CliRunner()
    obj = {"output_format": "json"}

    shown = runner.invoke(module.brand, ["show"], obj=obj)
    listed = runner.invoke(module.brand, ["list"], obj=obj)

    assert shown.exit_code == 0, shown.output
    assert '"name": "AITBC"' in shown.output
    assert listed.exit_code == 0, listed.output
    assert '"demo"' in listed.output


def test_active_plugin_without_agent_core_is_a_cli_error(monkeypatch):
    module = _import_brand_without_agent_core(monkeypatch)
    monkeypatch.setenv("AITBC_ACTIVE_PLUGIN", "custom")

    result = CliRunner().invoke(module.brand, ["show"], obj={"output_format": "json"})

    assert result.exit_code == 1
    assert "Brand plugins require the optional aitbc-agent-core package" in result.output
    assert "Traceback" not in result.output
