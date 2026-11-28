"""#3193: security_hardening.sh must not clobber logrotate or print API keys.

Two defects pinned here:

1. ``setup_log_rotation`` wrote ``/etc/logrotate.d/aitbc`` with ``daily``
   rotation for ``/var/log/aitbc/*.log``. The canonical
   ``scripts/deployment/aitbc-logrotate.conf`` (installed by setup.sh,
   reasserted by update.sh) is deliberately *size*-triggered: a daily pass
   truncates the live ``alerts.log`` the explorer history endpoint reads.
   The function is gone; the script must never write that file.

2. The completion summary echoed ``CLIENT/MINER/ADMIN_API_KEY=$...`` —
   putting the admin key in terminal scrollback and any captured install
   log. Keys live only in ``$API_KEYS_FILE`` (0600); the script points at
   the path instead.
"""

import re
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "utils" / "security_hardening.sh"


def _code() -> str:
    return "\n".join(line.split("#", 1)[0] for line in SCRIPT.read_text().splitlines())


def test_no_logrotate_write_anywhere():
    code = _code()
    assert "logrotate.d/aitbc" not in code
    assert "setup_log_rotation" not in code


def test_canonical_logrotate_conf_still_exists_and_is_size_triggered():
    conf = Path(__file__).resolve().parents[2] / "scripts" / "deployment" / "aitbc-logrotate.conf"
    text = conf.read_text()
    assert "size 20M" in text
    assert "copytruncate" in text


def test_no_api_key_values_echoed():
    for i, line in enumerate(SCRIPT.read_text().splitlines(), 1):
        code = line.split("#", 1)[0]
        if not re.search(r"\becho\b", code):
            continue
        for var in ("CLIENT_KEY", "MINER_KEY", "ADMIN_KEY", "WALLET_PASSWORD"):
            assert f"${var}" not in code and f"${{{var}}}" not in code, f"{SCRIPT.name}:{i}: {line.strip()}"


def test_summary_points_at_key_file():
    text = SCRIPT.read_text()
    assert "API Keys Location: $API_KEYS_FILE" in text
