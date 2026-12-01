"""Systemd-credential secret resolution (AUDIT-KEYCUSTODY-1, #3140).

Crown-jewel keys (validator/proposer/slashing/treasury signing keys) must
not live as plaintext environment variables: env files and
``/proc/<pid>/environ`` hand an ``aitbc``-user compromise permanent
offline signing power. The proven in-repo pattern is the ops-signer's
systemd credential (``LoadCredentialEncrypted=`` + ``systemd-creds
decrypt`` fallback for LXC hosts where credential mounts yield nothing).

``resolve_secret`` generalizes that pattern for every secret env var:

1. ``$CREDENTIALS_DIRECTORY/<cred>`` — systemd-mounted credential file
   (covers ``LoadCredential=`` and ``LoadCredentialEncrypted=``).
2. Sealed file via ``systemd-creds decrypt`` — ``<ENV>_CREDENTIAL_FILE``
   override, else ``$AITBC_CONFIG_DIR/credentials/<cred>`` (the
   ops-signer ``/etc/aitbc/credentials/`` convention).
3. The environment variable itself — the compatibility path every
   existing deployment already uses.

The credential wins when both sources exist so a migrated unit can drop
the env entry without a code change. Values are never logged.
"""

from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path

from .env import subprocess_env

_CREDENTIAL_TIMEOUT_S = 10.0
_CRED_NAME_RE = re.compile(r"^[A-Za-z0-9_.-]+$")


def credential_name_for(env_name: str) -> str:
    """Map an env var name to the conventional credential name.

    ``PROPOSER_KEY`` -> ``proposer-key`` (ops-signer style: lowercase,
    underscores to dashes).
    """
    return env_name.lower().replace("_", "-")


def _read_credential_file(path: Path) -> str | None:
    try:
        value = path.read_text().strip()
    except OSError:
        return None
    return value or None


def _credentials_dir_secret(cred: str) -> str | None:
    cred_dir = os.environ.get("CREDENTIALS_DIRECTORY")
    if not cred_dir:
        return None
    return _read_credential_file(Path(cred_dir) / cred)


def _is_file(path: Path) -> bool:
    """``is_file()`` that treats any stat failure as absent.

    ``Path.is_file()`` only swallows ENOENT-class errnos; EACCES on a
    non-traversable credentials dir propagates and crashed settings init
    on node2 (#3801). Every probe failure must fall through to the env
    path — availability first.
    """
    try:
        return path.is_file()
    except OSError:
        return False


def _sealed_credential_secret(env_name: str, cred: str) -> str | None:
    """LXC fallback: ``systemd-creds decrypt`` the sealed credential file.

    Fixed argv, no shell; the secret never enters argv, env or logs. Any
    failure (missing file, missing binary, wrong host key, timeout) falls
    through to the env var — availability first, the env path is the
    status quo anyway.
    """
    candidates: list[Path] = []
    override = os.environ.get(f"{env_name}_CREDENTIAL_FILE")
    if override:
        candidates.append(Path(override))
    else:
        from aitbc.constants import CONFIG_DIR

        candidates.append(CONFIG_DIR / "credentials" / cred)
    path = next((p for p in candidates if _is_file(p)), None)
    if path is None:
        return None
    argv = ["systemd-creds", "decrypt", f"--name={cred}", str(path), "-"]
    try:
        proc = subprocess.run(
            argv,
            capture_output=True,
            timeout=_CREDENTIAL_TIMEOUT_S,
            check=False,
            env=subprocess_env(),
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if proc.returncode != 0:
        return None
    try:
        value = proc.stdout.decode().strip()
    except UnicodeDecodeError:
        return None
    return value or None


def credential_secret(env_name: str, *, credential_name: str | None = None) -> str | None:
    """Resolve ``env_name`` from systemd credentials only.

    Returns the credential value, or ``None`` when no credential is mounted
    or decryptable — callers keep their existing env/file fallback. Use
    this (not ``resolve_secret``) where the env value may live in a
    dotenv/env_file rather than ``os.environ``.
    """
    cred = credential_name or credential_name_for(env_name)
    if not _CRED_NAME_RE.fullmatch(cred):
        cred = credential_name_for(env_name)
    value = _credentials_dir_secret(cred)
    if value is None:
        value = _sealed_credential_secret(env_name, cred)
    return value


def resolve_secret(env_name: str, *, credential_name: str | None = None) -> str:
    """Resolve the secret carried by ``env_name``.

    Returns the systemd credential value when one is mounted or can be
    decrypted, otherwise the environment variable's value (``""`` when
    unset) — identical to ``os.getenv(env_name, "")`` on unmigrated hosts.
    """
    value = credential_secret(env_name, credential_name=credential_name)
    if value is not None:
        return value
    return os.getenv(env_name, "")
