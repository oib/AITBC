"""Agent-coordinator service environment resolution.

The coordinator's shared operator key (``COORDINATOR_API_KEY``)
authenticates admin-scoped routes as the ``OPERATOR_AGENT_ID`` principal.
On hub nodes it is provisioned in the service env file, which the generic
``_cli_env_files()`` list does not read — this mirrors ``miner_env.py``'s
targeted lookup so operations commands can present the canonical operator
credential (#4947).
"""

from __future__ import annotations

import os

COORDINATOR_ENV_FILE = "/etc/aitbc/aitbc-agent-coordinator.env"


def coordinator_api_key(env_file: str = COORDINATOR_ENV_FILE) -> str | None:
    """Return ``COORDINATOR_API_KEY`` from the process env or service env file.

    Real environment variables win over the file; unreadable files are
    treated as absent because the path exists only on coordinator hosts.
    """
    value = os.environ.get("COORDINATOR_API_KEY")
    if value:
        return value
    try:
        with open(env_file) as handle:
            for raw in handle:
                line = raw.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, _, val = line.partition("=")
                if key.strip() == "COORDINATOR_API_KEY":
                    val = val.strip().strip("'\"")
                    if val:
                        return val
    except OSError:
        pass
    return None
