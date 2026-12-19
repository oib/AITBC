"""Configuration commands for AITBC CLI"""

from __future__ import annotations

# ``set``/``list``/``get`` are click Commands in this module — reach the
# builtins explicitly wherever the real types are needed (runtime calls
# and mypy-visible annotations alike).
from builtins import list as _builtin_list
from builtins import set as _builtin_set

import json
import os
import shlex
import subprocess
from pathlib import Path
from typing import Any

import click
import yaml

from ..config import CONFIG_FILE_KEYS, _parse_env_file, default_config_path, get_config
from ..utils import error, output, resolve_output_format, success, warning
from ..utils.wallet_loader import validate_wallet_name


def _profile_file_for(name: str) -> Path | None:
    """Resolve ``--name`` to a path inside the profiles dir, or None if unsafe.

    The name is joined raw into ``profiles_dir / f"{name}.yaml"`` — without
    validation ``../../x`` writes/reads/deletes arbitrary ``*.yaml`` files and
    ``load`` overwrites the active config with attacker-chosen contents
    (AUDIT-EDGE-CLI-PROFILE-TRAVERSAL). Same charset as wallet names (#846).
    """
    try:
        safe = validate_wallet_name(name)
    except ValueError:
        return None
    return Path.home() / ".config" / "aitbc" / "profiles" / f"{safe}.yaml"


def _local_config_path() -> Path:
    """The config file non-``--global`` commands read and write.

    Mirrors the loader (:func:`aitbc_cli.config.default_config_path`):
    ``AITBC_CONFIG_FILE``, then ``./.aitbc.yaml`` when it exists — the file
    get_config() actually loaded — and otherwise the per-user
    ``~/.aitbc.yaml``. ``config set`` therefore updates the loaded config in
    place instead of writing a CWD-dependent shadow file (GAP-39).
    """
    return default_config_path()


def _global_config_path(create: bool = False) -> Path:
    """The ``--global`` config file: ``~/.config/aitbc/config.yaml``."""
    config_dir = Path.home() / ".config" / "aitbc"
    if create:
        config_dir.mkdir(parents=True, exist_ok=True)
    return config_dir / "config.yaml"


# ``config set`` value coercion: these keys are integers/booleans in CLIConfig.
_INT_CONFIG_KEYS = {
    "timeout",
    "edge_api_port",
    "energy_pricing_chain_id",
    "energy_quote_lifetime_seconds",
    "energy_max_rate_age_seconds",
}
_BOOL_CONFIG_KEYS: set[str] = set()

_TRUE_VALUES = {"1", "true", "yes", "on"}
_FALSE_VALUES = {"0", "false", "no", "off"}


# ``config get`` refuses secret-class key names via the shared token rules
# in system.py (_field_name_denied), minus the connection-string class:
# ``exchange_service_url``/``coordinator_api_url`` are documented lookups,
# so a credential-bearing *value* is refused by the shape check in `get`
# instead of refusing every *_url name.
def _config_key_denied(name: str) -> bool:
    from .system import _field_name_denied

    return _field_name_denied(name, deny_conn_strings=False)


_REDACTED = "***REDACTED***"


def _secret_config_key(name: str) -> bool:
    """Secret-class config key names for export/import redaction (#4729).

    Same shared rules as ``config get``/``system env-set`` — api_key,
    wallet_api_key, *_private_key, credential-shaped names — minus the
    connection-string class so documented ``*_url`` values stay visible.
    """
    return _config_key_denied(str(name))


# Success messages for the keys that already had one; every other accepted
# key gets the generic ``{key} set to: {value}`` line.
_SET_MESSAGES = {
    "api_key": "API key set (use --global to set permanently)",
    "coordinator_api_url": "Coordinator API URL set to: {value}",
    "agent_coordinator_url": "Agent coordinator URL set to: {value}",
    "timeout": "Timeout set to: {value}s",
}


@click.group(
    epilog="""Examples:

  aitbc config show

  aitbc config set --key timeout --value 60"""
)
def config():
    """Show, set, import, export, reset, and check AITBC CLI configuration."""
    pass


@config.command(
    epilog="""Examples:

  aitbc config show

  aitbc --output json config show"""
)
@click.pass_context
def show(ctx):
    """Show the current configuration, with API keys redacted."""
    config = ctx.obj.get("config") or get_config()

    config_dict = {
        "coordinator_api_url": config.coordinator_api_url,
        "agent_coordinator_url": config.agent_coordinator_url,
        "api_key": _REDACTED if config.api_key else None,
        "timeout": getattr(config, "timeout", 30),
        "config_file": getattr(config, "config_file", None),
    }

    output(config_dict, resolve_output_format(ctx))


def _effective_config_value(key: str):
    """Resolve a key against the effective CLIConfig (env vars + defaults).

    Returns the scalar value, or None when the key has no effective value.
    SecretStr fields and empty strings are treated as unset — ``config get``
    must never become a secret-read path.
    """
    config = get_config()
    attr = "coordinator_api_url" if key == "coordinator_url" else key
    value = getattr(config, attr, None)
    if value is None or hasattr(value, "get_secret_value"):
        return None
    if isinstance(value, bool):
        return value
    if isinstance(value, (str, int, float)):
        return value if value != "" else None
    return None


@config.command(
    name="get",
    epilog="""Examples:

  aitbc config get

  aitbc config get exchange_service_url

  aitbc config get timeout --global""",
)
@click.argument("key", required=False)
@click.option("--global", "global_config", is_flag=True, help="Read the global config file")
@click.pass_context
def get(ctx, key: str | None, global_config: bool):
    """Print the stored value of one config key.

    Without a key, shows the current configuration (alias for show). With a
    key, prints its stored value; exits nonzero when the key is absent, and
    refuses sensitive key names outright.
    """
    if key is None:
        return ctx.invoke(show)
    if _config_key_denied(key):
        error(f"Refusing to read sensitive config key: {key}")
        ctx.exit(1)
        return
    config_file = _global_config_path() if global_config else _local_config_path()
    config_data: dict = {}
    if config_file.exists():
        with open(config_file) as f:
            config_data = yaml.safe_load(f) or {}
    if key not in config_data:
        # Fall back to the effective config (env vars + file merge + defaults),
        # the same resolution `config show` uses — fleet nodes often run
        # env-only with no YAML at AITBC_CONFIG_FILE (#2105).
        effective = _effective_config_value(key)
        if effective is not None:
            if isinstance(effective, str):
                from .system import _field_value_shape_denied

                if (shape := _field_value_shape_denied(effective)) is not None:
                    error(f"Refusing to read secret-shaped config value ({shape}): {key}")
                    ctx.exit(1)
                    return
            output({"key": key, "value": effective, "source": "effective"}, resolve_output_format(ctx))
            return
        error(f"Config key not set: {key} ({config_file})")
        ctx.exit(1)
        return
    value = config_data[key]
    if isinstance(value, str):
        from .system import _field_value_shape_denied

        if (shape := _field_value_shape_denied(value)) is not None:
            error(f"Refusing to read secret-shaped config value ({shape}): {key}")
            ctx.exit(1)
            return
    output({"key": key, "value": value}, resolve_output_format(ctx))


@config.command(
    epilog="""Examples:

  aitbc config set --key coordinator_api_url --value http://hub.example.net:8201

  aitbc config set --key timeout --value 60 --global"""
)
@click.option("--key", "key", required=True, help="The Key.")
@click.option("--value", "value", required=True, help="The Value.")
@click.option("--global", "global_config", is_flag=True, help="Set global config")
@click.pass_context
def set(ctx, key: str, value: str, global_config: bool):
    """Set a configuration value in the local or global config file."""
    config_file = _global_config_path(create=True) if global_config else _local_config_path()

    # Load existing config
    if config_file.exists():
        with open(config_file) as f:
            config_data = yaml.safe_load(f) or {}
    else:
        config_data = {}

    # ``coordinator_url`` is the legacy spelling of coordinator_api_url;
    # _load_config_file maps it on read, so write the modern key. Every
    # other accepted key is one get_config() honours (CONFIG_FILE_KEYS).
    if key == "coordinator_url":
        key = "coordinator_api_url"

    if key in _INT_CONFIG_KEYS:
        try:
            config_data[key] = int(value)
        except ValueError:
            error(f"{key.capitalize()} must be an integer")
            ctx.exit(1)
    elif key in _BOOL_CONFIG_KEYS:
        lowered = value.lower()
        if lowered in _TRUE_VALUES:
            config_data[key] = True
        elif lowered in _FALSE_VALUES:
            config_data[key] = False
        else:
            error(f"{key.capitalize()} must be a boolean (true/false)")
            ctx.exit(1)
    elif key in CONFIG_FILE_KEYS or key == "api_key":
        config_data[key] = value
    else:
        error(f"Unknown configuration key: {key}")
        ctx.exit(1)

    if resolve_output_format(ctx) == "table":
        success(_SET_MESSAGES.get(key, "{key} set to: {value}").format(key=key, value=value))

    # Save config (an AITBC_CONFIG_FILE target may live in a new directory)
    config_file.parent.mkdir(parents=True, exist_ok=True)
    with open(config_file, "w") as f:
        yaml.dump(config_data, f, default_flow_style=False)

    output({"config_file": str(config_file), "key": key, "value": value}, resolve_output_format(ctx))


@config.command(
    epilog="""Examples:

  aitbc config path

  aitbc config path --global"""
)
@click.option("--global", "global_config", is_flag=True, help="Show global config")
@click.pass_context
def path(ctx, global_config: bool):
    """Show the path to the local or global configuration file."""
    config_file = _global_config_path() if global_config else _local_config_path()

    output({"config_file": str(config_file), "exists": config_file.exists()}, resolve_output_format(ctx))


@config.command(
    epilog="""Examples:

  aitbc config edit

  aitbc config edit --global"""
)
@click.option("--global", "global_config", is_flag=True, help="Edit global config")
@click.pass_context
def edit(ctx, global_config: bool):
    """Open the configuration file in the default editor."""
    config_file = _global_config_path(create=True) if global_config else _local_config_path()

    # Create if doesn't exist
    if not config_file.exists():
        config = ctx.obj.get("config") or get_config()
        config_data = {
            "coordinator_api_url": config.coordinator_api_url,
            "agent_coordinator_url": config.agent_coordinator_url,
            "timeout": getattr(config, "timeout", 30),
        }
        with open(config_file, "w") as f:
            yaml.dump(config_data, f, default_flow_style=False)

    # Open in editor
    editor = os.getenv("EDITOR", "nano").strip() or "nano"
    editor_cmd = shlex.split(editor)
    subprocess.run([*editor_cmd, str(config_file)], check=False)


@config.command(
    epilog="""Examples:

  aitbc config reset

  aitbc config reset --global"""
)
@click.option("--global", "global_config", is_flag=True, help="Reset global config")
@click.pass_context
def reset(ctx, global_config: bool):
    """Reset the local or global configuration to defaults."""
    config_file = _global_config_path() if global_config else _local_config_path()

    if not config_file.exists():
        output({"message": "No configuration file found"}, resolve_output_format(ctx))
        return

    if not click.confirm(f"Reset configuration at {config_file}?"):
        return

    # Remove config file
    config_file.unlink()
    success("Configuration reset to defaults")


@config.command(
    epilog="""Examples:

  aitbc config export

  aitbc config export --format json"""
)
@click.option("--format", "output_format", type=click.Choice(["yaml", "json"]), default="yaml", help="Output format")
@click.option("--global", "global_config", is_flag=True, help="Export global config")
@click.pass_context
def export(ctx, output_format: str, global_config: bool):
    """Export the configuration as YAML or JSON, with API keys redacted."""
    config_file = _global_config_path() if global_config else _local_config_path()

    if not config_file.exists():
        error("No configuration file found")
        ctx.exit(1)

    with open(config_file) as f:
        config_data = yaml.safe_load(f) or {}

    # Redact secret-class keys via the shared deny list — api_key alone let
    # wallet_api_key and friends print in clear (#4729). Connection-string
    # names (*_url) stay visible, same as `config get`.
    if isinstance(config_data, dict):
        for key in config_data:
            if _secret_config_key(key):
                config_data[key] = _REDACTED

    if output_format == "json":
        click.echo(json.dumps(config_data, indent=2))
    else:
        click.echo(yaml.dump(config_data, default_flow_style=False))


@config.command(
    epilog="""Examples:

  aitbc config import --file-path /tmp/aitbc.yaml

  aitbc config import --file-path /tmp/aitbc.yaml --global --merge"""
)
@click.option("--file-path", "file_path", required=True, help="Path to the file.")
@click.option("--merge", is_flag=True, help="Merge with existing config")
@click.option("--global", "global_config", is_flag=True, help="Import to global config")
@click.pass_context
def import_config(ctx, file_path: str, merge: bool, global_config: bool):
    """Import a configuration file into the local or global config."""
    import_file = Path(file_path)

    if not import_file.exists():
        error(f"File not found: {file_path}")
        ctx.exit(1)

    # Load import file
    try:
        with open(import_file) as f:
            if import_file.suffix.lower() == ".json":
                import_data = json.load(f)
            else:
                import_data = yaml.safe_load(f)
    except json.JSONDecodeError:
        error("Invalid JSON data")
        ctx.exit(1)
    except (OSError, ValueError, yaml.YAMLError) as e:
        error(f"Failed to parse file: {e}")
        ctx.exit(1)

    # An export writes the redaction placeholder for secret-class keys;
    # importing it back would silently overwrite real credentials with the
    # literal string — skip placeholders instead (#4729).
    if isinstance(import_data, dict):
        skipped = sorted(k for k, v in import_data.items() if isinstance(v, str) and v == _REDACTED)
        for key in skipped:
            import_data.pop(key)
        if skipped:
            warning(f"Skipped redacted placeholder(s): {', '.join(skipped)}")

    # Determine target config file
    config_file = _global_config_path(create=True) if global_config else _local_config_path()

    # Load existing config if merging
    if merge and config_file.exists():
        with open(config_file) as f:
            config_data = yaml.safe_load(f) or {}
        config_data.update(import_data)
    else:
        config_data = import_data

    # Save config
    config_file.parent.mkdir(parents=True, exist_ok=True)
    with open(config_file, "w") as f:
        yaml.dump(config_data, f, default_flow_style=False)

    if resolve_output_format(ctx) == "table":
        success(f"Configuration imported to {config_file}")


@config.command(
    epilog="""Examples:

  aitbc config validate

  aitbc --output json config validate"""
)
@click.pass_context
def validate(ctx):
    """Validate the current configuration for missing or invalid values."""
    config = ctx.obj.get("config") or get_config()

    errors = []
    warnings = []

    # Validate coordinator API URL (used by ai/job commands)
    if not config.coordinator_api_url:
        errors.append("Coordinator API URL is not set")
    elif not config.coordinator_api_url.startswith(("http://", "https://")):
        errors.append("Coordinator API URL must start with http:// or https://")

    # Validate API key
    if not config.api_key:
        warnings.append("API key is not set")
    elif len(config.api_key) < 10:
        errors.append("API key appears to be too short")

    # Validate timeout
    timeout = getattr(config, "timeout", 30)
    if not isinstance(timeout, int | float) or timeout <= 0:
        errors.append("Timeout must be a positive number")

    # Output results
    result = {"valid": len(errors) == 0, "errors": errors, "warnings": warnings}

    if errors:
        error("Configuration validation failed")
        ctx.exit(1)
    elif warnings:
        if resolve_output_format(ctx) == "table":
            success("Configuration valid with warnings")
    else:
        if resolve_output_format(ctx) == "table":
            success("Configuration is valid")

    output(result, resolve_output_format(ctx))


@config.command(
    epilog="""Examples:

  aitbc config environments

  aitbc --output json config environments"""
)
@click.pass_context
def environments(ctx):
    """List available configuration environments and their API key status."""
    env_vars = [
        "AITBC_COORDINATOR_URL",
        "AITBC_API_KEY",
        "AITBC_TIMEOUT",
        "AITBC_CONFIG_FILE",
        "CLIENT_API_KEY",
        "MINER_API_KEY",
        "ADMIN_API_KEY",
    ]

    env_data = {}
    for var in env_vars:
        value = os.getenv(var)
        if value:
            if _secret_config_key(var):
                value = _REDACTED
            env_data[var] = value

    output(
        {"environment_variables": env_data, "note": "Use export VAR=value to set environment variables"},
        resolve_output_format(ctx),
    )


@config.group(
    epilog="""Examples:

  aitbc config profiles list

  aitbc config profiles save --name production"""
)
def profiles():
    """Save, load, list, and delete configuration profiles."""
    pass


def _profile_snapshot() -> dict[str, Any]:
    """Snapshot the active config file's keys for ``profiles save``.

    The profile must round-trip what ``config set``/``unset`` wrote — not a
    three-field projection of the effective config, which silently dropped
    every other key (``edge_api_host``, ``chain_id``, ...; #4901). Env vars
    and defaults are deliberately NOT frozen in: the snapshot is the file
    ``_local_config_path()`` resolves, falling back to the historical
    three-field effective-config shape when no file exists. Secret-class
    keys are dropped — profiles must never carry credentials (#4729).
    """
    config_file = _local_config_path()
    data: dict[str, Any] = {}
    if config_file.exists():
        try:
            loaded = yaml.safe_load(config_file.read_text())
        except (OSError, yaml.YAMLError):
            loaded = None
        if isinstance(loaded, dict):
            data = dict(loaded)
    if not data:
        config = get_config()
        data = {
            "coordinator_api_url": config.coordinator_api_url,
            "agent_coordinator_url": config.agent_coordinator_url,
            "timeout": getattr(config, "timeout", 30),
        }
    return {k: v for k, v in data.items() if not _secret_config_key(str(k))}


@profiles.command(
    epilog="""Examples:

  aitbc config profiles save --name production

  aitbc config profiles save --name shop"""
)
@click.option("--name", "name", required=True, help="Wallet name.")
@click.pass_context
def save(ctx, name: str):
    """Save the current configuration as a named profile."""
    # Create profiles directory
    profiles_dir = Path.home() / ".config" / "aitbc" / "profiles"
    profiles_dir.mkdir(parents=True, exist_ok=True)

    profile_file = _profile_file_for(name)
    if profile_file is None:
        error(f"Invalid profile name {name!r}: letters, digits, '-', '_' and '.' only, not starting with a dot")
        ctx.exit(1)
        return

    profile_data = _profile_snapshot()

    with open(profile_file, "w") as f:
        yaml.dump(profile_data, f, default_flow_style=False)

    if resolve_output_format(ctx) == "table":
        success(f"Profile '{name}' saved")


@profiles.command(
    epilog="""Examples:

  aitbc config profiles list

  aitbc --output json config profiles list"""
)
@click.pass_context
def list(ctx):
    """List all saved configuration profiles with their settings."""
    profiles_dir = Path.home() / ".config" / "aitbc" / "profiles"

    if not profiles_dir.exists():
        output({"profiles": []}, resolve_output_format(ctx))
        return

    profiles = []
    for profile_file in profiles_dir.glob("*.yaml"):
        with open(profile_file) as f:
            profile_data = yaml.safe_load(f)

        profiles.append(
            {
                "name": profile_file.stem,
                "coordinator_api_url": profile_data.get("coordinator_api_url"),
                "agent_coordinator_url": profile_data.get("agent_coordinator_url"),
                "timeout": profile_data.get("timeout", 30),
            }
        )

    output({"profiles": profiles}, resolve_output_format(ctx))


@profiles.command(
    epilog="""Examples:

  aitbc config profiles load --name production

  aitbc config profiles load --name shop"""
)
@click.option("--name", "name", required=True, help="Wallet name.")
@click.pass_context
def load(ctx, name: str):
    """Load a saved configuration profile into the active config file."""
    profile_file = _profile_file_for(name)
    if profile_file is None:
        error(f"Invalid profile name {name!r}: letters, digits, '-', '_' and '.' only, not starting with a dot")
        ctx.exit(1)
        return

    if not profile_file.exists():
        error(f"Profile '{name}' not found")
        ctx.exit(1)

    with open(profile_file) as f:
        profile_data = yaml.safe_load(f)

    # Load into the config file get_config() would read back.
    config_file = _local_config_path()

    config_file.parent.mkdir(parents=True, exist_ok=True)
    with open(config_file, "w") as f:
        yaml.dump(profile_data, f, default_flow_style=False)

    if resolve_output_format(ctx) == "table":
        success(f"Profile '{name}' loaded")


@profiles.command(
    epilog="""Examples:

  aitbc config profiles delete --name old-profile

  aitbc config profiles delete --name production"""
)
@click.option("--name", "name", required=True, help="Wallet name.")
@click.pass_context
def delete(ctx, name: str):
    """Delete a saved configuration profile from the profiles directory."""
    profile_file = _profile_file_for(name)
    if profile_file is None:
        error(f"Invalid profile name {name!r}: letters, digits, '-', '_' and '.' only, not starting with a dot")
        ctx.exit(1)
        return

    if not profile_file.exists():
        error(f"Profile '{name}' not found")
        ctx.exit(1)

    if not click.confirm(f"Delete profile '{name}'?"):
        return

    profile_file.unlink()
    if resolve_output_format(ctx) == "table":
        success(f"Profile '{name}' deleted")


@config.command(
    name="set-secret",
    epilog="""Examples:

  aitbc config set-secret --key api_key --value secret123

  aitbc config set-secret --key openai_api_key --value sk-...""",
)
@click.option("--key", "key", required=True, help="The Key.")
@click.option("--value", "value", required=True, help="The Value (stored base64-encoded — NOT encrypted).")
@click.pass_context
def set_secret(ctx, key: str, value: str):
    """Set a secret value in the local secrets file.

    Values are base64-encoded for CLI compatibility, not encrypted — anyone
    who can read ``~/.config/aitbc/secrets.json`` recovers the plaintext
    (#2797). The file is mode 0600 in a 0700 directory; treat it like a
    password store, not a vault.
    """
    from ..utils import encode_value

    config_dir = Path.home() / ".config" / "aitbc"
    config_dir.mkdir(parents=True, exist_ok=True)
    config_dir.chmod(0o700)
    secrets_file = config_dir / "secrets.json"

    secrets = {}
    if secrets_file.exists():
        with open(secrets_file) as f:
            secrets = json.load(f)

    secrets[key] = encode_value(value)

    # Create with 0600 already set rather than writing first and chmod'ing after.
    # open(..., "w") applies the process umask (commonly 0644), so the previous order
    # left the file group/world-readable for the duration of the write -- a window any
    # local user could read. os.open with the mode argument closes it.
    fd = os.open(secrets_file, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(secrets, f, indent=2)

    # Re-assert for a pre-existing file: the mode argument to os.open only applies on
    # creation, so an already-present file keeps whatever permissions it had.
    secrets_file.chmod(0o600)

    if resolve_output_format(ctx) == "table":
        success(f"Secret '{key}' saved (base64-encoded, not encrypted)")
    output({"key": key, "status": "base64-encoded"}, resolve_output_format(ctx))

    # Audit that a secret was written (#2421) — the key name only,
    # never the secret value itself.
    from ..utils.secure_audit import try_log_action

    try_log_action("config_set_secret", {"key": key})


@config.command(
    name="get-secret",
    epilog="""Examples:

  aitbc config get-secret --key api_key

  aitbc config get-secret --key openai_api_key""",
)
@click.option("--key", "key", required=True, help="The Key.")
@click.pass_context
def get_secret(ctx, key: str):
    """Get a decoded secret value from the local secrets file."""
    from ..utils import decode_value

    secrets_file = Path.home() / ".config" / "aitbc" / "secrets.json"

    if not secrets_file.exists():
        error("No secrets file found")
        ctx.exit(1)
        return

    with open(secrets_file) as f:
        secrets = json.load(f)

    if key not in secrets:
        error(f"Secret '{key}' not found")
        ctx.exit(1)
        return

    decoded = decode_value(secrets[key])
    output({"key": key, "value": decoded}, resolve_output_format(ctx))


# Fleet env-file directory probed by ``config check-keys``; a module
# constant so tests can point it at a tmp dir.
_ETC_AITBC_DIR = Path("/etc/aitbc")


def _env_file_key_sources() -> dict[str, _builtin_list[str]]:
    """Map env-key name -> source labels across on-disk env files (#2420).

    Fleet API keys live in ``/etc/aitbc/*.env`` service files and
    ``~/.aitbc/credentials.env`` — none of which are in the interactive
    shell's environment, so an env-only probe reports them missing on a
    working node. Values are never retained, only which file defined them.
    """
    sources: dict[str, _builtin_list[str]] = {}
    candidates: _builtin_list[Path] = []
    try:
        candidates.extend(sorted(_ETC_AITBC_DIR.glob("*.env")))
    except OSError:
        pass
    cred_env = Path.home() / ".aitbc" / "credentials.env"
    if cred_env.exists():
        candidates.append(cred_env)
    for path in candidates:
        label = f"env-file:{path}"
        for key, value in _parse_env_file(path).items():
            if value:
                sources.setdefault(key, []).append(label)
    return sources


def _secrets_file_keys() -> _builtin_set[str]:
    """Key names present in ``~/.config/aitbc/secrets.json`` (values stay encoded).

    Returned lowercased: ``set-secret`` stores the ``--key`` spelling
    verbatim, and callers probe with env-var casing — compare case-folded on
    both sides or an upper-case stored key reports as missing (#2420).
    """
    secrets_file = Path.home() / ".config" / "aitbc" / "secrets.json"
    try:
        if not secrets_file.exists():
            return _builtin_set()
        data = json.loads(secrets_file.read_text())
    except (OSError, json.JSONDecodeError):
        return _builtin_set()
    return _builtin_set(str(k).lower() for k in data) if isinstance(data, dict) else _builtin_set()


def _key_source_labels(
    key: str, file_sources: dict[str, _builtin_list[str]], secret_keys: _builtin_set[str]
) -> _builtin_list[str]:
    """Every source that defines ``key`` — env, env files, secrets store."""
    # MINER_API_KEYS (plural) is the fleet's real miner credential shape —
    # a JSON list or comma list _resolve_api_key already knows how to read.
    aliases = [key, "MINER_API_KEYS"] if key == "MINER_API_KEY" else [key]
    labels: _builtin_list[str] = []
    for alias in aliases:
        if os.getenv(alias):
            labels.append("env")
        labels.extend(file_sources.get(alias, []))
        if alias.lower() in secret_keys:
            labels.append("secrets-file")
    return sorted(_builtin_set(labels))


@config.command(
    epilog="""Examples:

  aitbc config check-keys

  aitbc config check-keys --strict"""
)
@click.option("--strict", is_flag=True, help="Exit with error if any required key is missing")
@click.pass_context
def check_keys(ctx, strict: bool):
    """Check which environment API keys are configured and required.

    Probes every source the CLI and fleet services actually read — the
    process environment, ``/etc/aitbc/*.env`` and
    ``~/.aitbc/credentials.env`` files, and the ``set-secret`` store —
    not just ``os.environ``, so a key provisioned for a systemd unit is
    not reported missing (#2420). Session credentials from ``auth login``
    are a different store; ``aitbc auth status`` reports those.
    """
    required_keys = [
        "AITBC_API_KEY",
        "CLIENT_API_KEY",
        "MINER_API_KEY",
        "ADMIN_API_KEY",
        "COORDINATOR_API_KEY",
        # Governance-service write key (#1873 perimeter, #2411): every node
        # runs :8105 with auth_enabled=true, so without this key all
        # `aitbc governance` writes 401 — exactly the blind spot the S17
        # replay hit when check-keys reported "all required present" while
        # the write key sat unlisted in /etc/aitbc/aitbc-governance.env.
        "GOVERNANCE_API_KEY",
    ]
    optional_keys = [
        "OPENAI_API_KEY",
        "GOOGLE_TRANSLATE_API_KEY",
        "DEEPL_API_KEY",
        "EXCHANGE_API_KEY",
    ]

    file_sources = _env_file_key_sources()
    secret_keys = _secrets_file_keys()

    results: _builtin_list[dict[str, Any]] = []
    missing_required = []

    for key in required_keys + optional_keys:
        sources = _key_source_labels(key, file_sources, secret_keys)
        entry: dict[str, Any] = {
            "key": key,
            "present": bool(sources),
            "source": sources[0] if sources else "none",
            "sources": sources,
            "required": key in required_keys,
        }
        env_value = os.getenv(key)
        if env_value:
            # Only report length; never print secrets.
            entry["length"] = len(env_value)
        if not sources and key in required_keys:
            missing_required.append(key)
        results.append(entry)

    summary = {
        "total": len(required_keys) + len(optional_keys),
        "required_present": len(required_keys) - len(missing_required),
        "required_total": len(required_keys),
        "missing_required": missing_required,
        "keys": results,
        "note": "Sources: env, env-file:<path>, secrets-file. Session credentials are reported by 'aitbc auth status'.",
    }

    if resolve_output_format(ctx) == "table":
        for entry in results:
            status = "present" if entry["present"] else "missing"
            level = "required" if entry["required"] else "optional"
            line = f"{entry['key']} ({level}): {status}"
            if entry["present"]:
                line += f" [{', '.join(str(s) for s in entry['sources'])}]"
                success(line)
            else:
                warning(line)
        if missing_required:
            warning(f"Missing required keys: {', '.join(missing_required)}")
        else:
            success("All required API keys are present")

    output(summary, resolve_output_format(ctx))

    if strict and missing_required:
        error("Required API keys are missing")
        ctx.exit(1)


@config.command(
    name="check",
    epilog="""Examples:

  aitbc config check

  aitbc --output json config check""",
)
@click.pass_context
def check(ctx):
    """Check configuration and environment API keys."""
    ctx.invoke(check_keys, strict=False)


@config.command(
    epilog="""Examples:

  aitbc config unset --key timeout

  aitbc config unset --key coordinator_api_url --global"""
)
@click.option("--key", "key", required=True, help="The Key.")
@click.option("--global", "global_config", is_flag=True, help="Unset from global config")
@click.pass_context
def unset(ctx, key: str, global_config: bool):
    """Remove a configuration key from the local or global config file."""
    config_file = _global_config_path() if global_config else _local_config_path()

    if not config_file.exists():
        output({"message": "No configuration file found"}, resolve_output_format(ctx))
        return

    with open(config_file) as f:
        config_data = yaml.safe_load(f) or {}

    if key not in config_data:
        output({"config_file": str(config_file), "key": key, "removed": False}, resolve_output_format(ctx))
        return

    del config_data[key]

    with open(config_file, "w") as f:
        yaml.dump(config_data, f, default_flow_style=False)

    if resolve_output_format(ctx) == "table":
        success(f"Removed '{key}' from {config_file}")
    output({"config_file": str(config_file), "key": key, "removed": True}, resolve_output_format(ctx))


# Add profiles group to config
config.add_command(profiles)
