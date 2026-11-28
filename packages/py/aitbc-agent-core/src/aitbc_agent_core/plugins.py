"""White-label plugin loader for agent ecosystem branding."""

from __future__ import annotations

import importlib.util
import os
import pathlib
import re
from dataclasses import dataclass
from types import ModuleType
from .branding import BrandSettings
from .roles import Role

# Plugin names become ``<name>.py`` inside plugins_dir, so they must be plain
# identifiers — anything else (``../outside``, ``/abs/path``, ``a.b``) is a
# path-traversal attempt, not a plugin name.
_PLUGIN_NAME_RE = re.compile(r"[A-Za-z0-9_-]+")

# Absolute default shared with the CLI (cli/aitbc_cli/commands/{brand,plugin}.py).
# The old default "plugins" resolved against the process CWD, so the directory
# a service loaded plugins from depended on where systemd happened to start it.
_DEFAULT_PLUGINS_DIR = "/opt/aitbc/plugins"


@dataclass(frozen=True)
class LoadedPlugin:
    """A validated brand plugin loaded from a Python module."""

    name: str
    brand: BrandSettings
    roles: dict[Role, str]
    identity_method: str


def _load_module(path: pathlib.Path) -> ModuleType:
    spec = importlib.util.spec_from_file_location(path.stem, path)
    if spec is None or spec.loader is None:
        raise ImportError(f"Could not create module spec for {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _parse_brand(name: str, module: ModuleType) -> BrandSettings:
    brand = getattr(module, "brand", None)
    if not isinstance(brand, BrandSettings):
        raise TypeError(f"Plugin {name} must define a 'brand: BrandSettings'")
    return brand


def _parse_roles(name: str, module: ModuleType) -> dict[Role, str]:
    raw_roles = getattr(module, "roles", {})
    if not isinstance(raw_roles, dict):
        raise TypeError(f"Plugin {name} 'roles' must be a dict")

    allowed = {role.value for role in Role}
    parsed: dict[Role, str] = {}
    for key, value in raw_roles.items():
        if isinstance(key, Role):
            parsed[key] = str(value)
        elif key in allowed:
            parsed[Role(key)] = str(value)
        else:
            raise ValueError(f"Plugin {name} has unknown role {key!r}; expected one of {allowed}")
    return parsed


def _parse_identity_method(name: str, module: ModuleType) -> str:
    identity_method = getattr(module, "identity_method", "did:aitbc")
    if not isinstance(identity_method, str):
        raise TypeError(f"Plugin {name} 'identity_method' must be a string")
    return identity_method


class PluginManager:
    """Load brand-specific plugins from a directory of Python files.

    ``load(name)`` executes ``<plugins_dir>/<name>.py`` — arbitrary code — so
    the name is restricted to ``[A-Za-z0-9_-]+`` and the resolved path must
    stay inside ``plugins_dir``. ``AITBC_PLUGINS_ALLOWLIST`` (comma-separated
    names) or the ``allowed_names`` argument restricts which plugins may load
    at all; unset means every file in the directory is loadable.
    """

    def __init__(
        self,
        plugins_dir: str | pathlib.Path | None = None,
        allowed_names: set[str] | None = None,
    ) -> None:
        if plugins_dir is not None:
            resolved = pathlib.Path(plugins_dir)
        else:
            resolved = pathlib.Path(os.getenv("AITBC_PLUGINS_DIR", _DEFAULT_PLUGINS_DIR))
        self.plugins_dir = resolved.expanduser().resolve()
        if allowed_names is None:
            raw = os.getenv("AITBC_PLUGINS_ALLOWLIST", "")
            allowed_names = {n.strip() for n in raw.split(",") if n.strip()} or None
        self._allowed_names = allowed_names

    def load(self, name: str) -> LoadedPlugin:
        """Load a plugin by name."""
        if not _PLUGIN_NAME_RE.fullmatch(name):
            raise ValueError(f"Invalid plugin name {name!r}: only letters, digits, '_' and '-' are allowed")
        if self._allowed_names is not None and name not in self._allowed_names:
            raise ValueError(f"Plugin {name!r} is not in the allowlist {sorted(self._allowed_names)}")

        path = (self.plugins_dir / f"{name}.py").resolve()
        if path.parent != self.plugins_dir:
            raise ValueError(f"Plugin {name!r} resolves outside plugins_dir {self.plugins_dir}")
        if not path.is_file():
            raise FileNotFoundError(f"Plugin {name} not found at {path}")

        module = _load_module(path)
        return LoadedPlugin(
            name=name,
            brand=_parse_brand(name, module),
            roles=_parse_roles(name, module),
            identity_method=_parse_identity_method(name, module),
        )

    def list_plugins(self) -> list[str]:
        """Return the names of available plugin files."""
        if not self.plugins_dir.is_dir():
            return []
        return sorted(
            path.stem for path in self.plugins_dir.iterdir() if path.suffix == ".py" and not path.stem.startswith(("_", "~"))
        )


def get_active_brand() -> BrandSettings:
    """Return the brand settings for the active plugin, or AITBC defaults."""
    active = os.getenv("AITBC_ACTIVE_PLUGIN")
    if not active:
        return BrandSettings.default()
    return PluginManager().load(active).brand
