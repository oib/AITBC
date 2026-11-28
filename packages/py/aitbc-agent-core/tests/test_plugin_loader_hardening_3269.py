"""#3269 — PluginManager.load must not execute files outside plugins_dir.

Before this change ``load(name)`` built ``plugins_dir / f"{name}.py"`` with
no name validation, so ``load("../outside")`` executed any reachable file;
the default ``plugins_dir`` was the CWD-relative ``"plugins"``; and nothing
restricted which plugins could load. ``get_active_brand()`` runs this at
import time in coordinator-api, trading and wallet when
``AITBC_ACTIVE_PLUGIN`` is set.

Now: names must match ``[A-Za-z0-9_-]+``, the resolved path must stay inside
``plugins_dir`` (a symlink escaping it is refused too), the default dir is
the absolute ``/opt/aitbc/plugins`` shared with the CLI, and
``AITBC_PLUGINS_ALLOWLIST``/``allowed_names`` can restrict loadable plugins.
"""

import pathlib

import pytest

from aitbc_agent_core.plugins import PluginManager, get_active_brand


def _write_plugin(directory: pathlib.Path, name: str) -> None:
    (directory / f"{name}.py").write_text(
        "from aitbc_agent_core.branding import BrandSettings\n"
        "brand = BrandSettings.default()\n"
        "roles = {}\n"
        "identity_method = 'did:test'\n"
    )


@pytest.fixture
def plugins_dir(tmp_path, monkeypatch):
    d = tmp_path / "plugins"
    d.mkdir()
    monkeypatch.setenv("AITBC_PLUGINS_DIR", str(d))
    monkeypatch.delenv("AITBC_PLUGINS_ALLOWLIST", raising=False)
    return d


@pytest.mark.parametrize(
    "bad_name",
    ["../outside", "..\\outside", "/etc/passwd", "a/b", "a.b", "", "name.py", " name", "na me", "na;me"],
)
def test_traversal_and_malformed_names_refused(plugins_dir, bad_name):
    with pytest.raises(ValueError, match="Invalid plugin name"):
        PluginManager().load(bad_name)


def test_dotdot_cannot_execute_outside_file(plugins_dir, tmp_path):
    """Decisive: a payload outside plugins_dir must never run."""
    marker = tmp_path / "pwned.marker"
    outside = tmp_path / "outside.py"
    outside.write_text(f"open({str(marker)!r}, 'w').write('x')\n")
    with pytest.raises(ValueError):
        PluginManager().load("../outside")
    assert not marker.exists()


def test_symlink_escaping_plugins_dir_refused(plugins_dir, tmp_path):
    target = tmp_path / "real.py"
    _write_plugin(tmp_path, "real")
    (plugins_dir / "link.py").symlink_to(target)
    with pytest.raises(ValueError, match="outside plugins_dir"):
        PluginManager().load("link")


def test_valid_plugin_still_loads(plugins_dir):
    _write_plugin(plugins_dir, "demo")
    plugin = PluginManager().load("demo")
    assert plugin.name == "demo"
    assert plugin.brand.name == "AITBC"


def test_default_plugins_dir_is_absolute(tmp_path, monkeypatch):
    monkeypatch.delenv("AITBC_PLUGINS_DIR", raising=False)
    pm = PluginManager()
    assert pm.plugins_dir.is_absolute()
    assert str(pm.plugins_dir) == "/opt/aitbc/plugins"


def test_explicit_dir_still_honored(plugins_dir):
    pm = PluginManager(plugins_dir)
    assert pm.plugins_dir == plugins_dir.resolve()


def test_allowlist_env_restricts_loads(plugins_dir, monkeypatch):
    _write_plugin(plugins_dir, "demo")
    _write_plugin(plugins_dir, "other")
    monkeypatch.setenv("AITBC_PLUGINS_ALLOWLIST", "demo")
    assert PluginManager().load("demo").name == "demo"
    with pytest.raises(ValueError, match="allowlist"):
        PluginManager().load("other")


def test_allowlist_ctor_arg(plugins_dir):
    _write_plugin(plugins_dir, "demo")
    _write_plugin(plugins_dir, "other")
    pm = PluginManager(allowed_names={"demo"})
    assert pm.load("demo").name == "demo"
    with pytest.raises(ValueError, match="allowlist"):
        pm.load("other")


def test_get_active_brand_rejects_traversal_name(plugins_dir, monkeypatch):
    monkeypatch.setenv("AITBC_ACTIVE_PLUGIN", "../outside")
    with pytest.raises(ValueError, match="Invalid plugin name"):
        get_active_brand()


def test_get_active_brand_default_without_env(plugins_dir, monkeypatch):
    monkeypatch.delenv("AITBC_ACTIVE_PLUGIN", raising=False)
    assert get_active_brand().name == "AITBC"
