"""#4142: the brand-plugin contract is `brand` only.

`roles` and `identity_method` were asked for by PLUGIN_SPEC but never consumed
— services take just `brand` via ``get_active_brand()``, and the two shipped
plugins gave role values opposite meanings. The fields were removed from the
contract, ``LoadedPlugin``, the shipped plugins, the ``plugin create``
skeleton, and ``aitbc plugin load`` output. Plugin files that still export the
legacy names must keep loading — the attributes are ignored, not rejected.
"""

from __future__ import annotations

import pathlib

from aitbc_agent_core.plugins import LoadedPlugin, PluginManager

REPO_ROOT = pathlib.Path(__file__).resolve().parents[4]
PLUGINS_DIR = REPO_ROOT / "plugins"


def test_loaded_plugin_contract_is_brand_only() -> None:
    assert set(LoadedPlugin.__dataclass_fields__) == {"name", "brand"}


def test_shipped_plugins_export_brand_only() -> None:
    for path in sorted(PLUGINS_DIR.glob("*.py")):
        if path.stem == "__init__":
            continue
        source = path.read_text()
        assert "roles" not in source, f"{path.name} still exports roles"
        assert "identity_method" not in source, f"{path.name} still exports identity_method"


def test_legacy_roles_and_identity_method_exports_are_ignored(tmp_path: pathlib.Path) -> None:
    """A plugin written against the old contract still loads; extras are ignored."""
    (tmp_path / "legacy.py").write_text(
        "from aitbc_agent_core.branding import BrandSettings\n"
        "brand = BrandSettings.default()\n"
        "roles = {'Provider': 'whatever-meaning-this-had'}\n"
        "identity_method = 'did:legacy'\n"
    )
    loaded = PluginManager(tmp_path).load("legacy")
    assert loaded.name == "legacy"
    assert loaded.brand.name == "AITBC"
    assert not hasattr(loaded, "roles")
    assert not hasattr(loaded, "identity_method")
