"""AUDIT-PL-PLUGIN-LOAD-RAW-TRACEBACK-AND-WALLET-NAME-HELP-1 (#4140).

``aitbc plugin load --name nosuch`` and ``--name ../x`` used to print a
raw Python traceback (FileNotFoundError / ValueError) — #428 fixed that
for ``brand show`` only. Load failures are now clean CLI errors, and the
``--name`` option is documented as "Plugin name." not "Wallet name."
"""

import pytest
from click.testing import CliRunner

from aitbc_cli.commands.plugin import plugin


@pytest.fixture
def runner():
    return CliRunner()


def _invoke_load(runner, args, plugins_dir):
    return runner.invoke(plugin, ["load", *args, "--plugins-dir", str(plugins_dir)], obj={"output_format": "table"})


def test_missing_plugin_is_clean_error_not_traceback(tmp_path, runner):
    result = _invoke_load(runner, ["--name", "nosuch"], tmp_path)
    assert result.exit_code != 0
    assert "Failed to load plugin 'nosuch'" in result.output
    assert "Traceback" not in result.output


def test_traversal_name_is_clean_error_not_traceback(tmp_path, runner):
    result = _invoke_load(runner, ["--name", "../escape"], tmp_path)
    assert result.exit_code != 0
    assert "Failed to load plugin" in result.output
    assert "Traceback" not in result.output


def test_broken_plugin_file_is_clean_error(tmp_path, runner):
    """A plugin whose top level raises ImportError/SyntaxError aborts cleanly."""
    (tmp_path / "broken.py").write_text("import no_such_module_xyz\n")
    result = _invoke_load(runner, ["--name", "broken"], tmp_path)
    assert result.exit_code != 0
    assert "Failed to load plugin 'broken'" in result.output
    assert "Traceback" not in result.output

    (tmp_path / "syntaxbad.py").write_text("def broken(:\n")
    result = _invoke_load(runner, ["--name", "syntaxbad"], tmp_path)
    assert result.exit_code != 0
    assert "Failed to load plugin 'syntaxbad'" in result.output
    assert "Traceback" not in result.output


def test_name_help_says_plugin_not_wallet(runner):
    result = runner.invoke(plugin, ["load", "--help"])
    assert result.exit_code == 0
    assert "Plugin name." in result.output
    assert "Wallet name." not in result.output
