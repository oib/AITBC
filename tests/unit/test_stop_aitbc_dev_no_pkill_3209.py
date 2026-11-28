"""#3209: stop-aitbc-dev.sh must not pkill -f service names.

``pkill -f "$service_name"`` matches the full command line of *every*
process — on a dev box that kills ``journalctl -u aitbc-…`` follows and
editors with unit files open. The force-stop path must stay inside the
unit's cgroup via ``systemctl kill``.
"""

import re
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "development" / "stop-aitbc-dev.sh"


def _code_lines():
    for i, line in enumerate(SCRIPT.read_text().splitlines(), 1):
        code = line.split("#", 1)[0]
        if code.strip():
            yield i, code


def test_no_pkill_invocation_anywhere():
    for i, code in _code_lines():
        assert not re.search(r"\bpkill\b", code), f"{SCRIPT.name}:{i}: {code.strip()}"


def test_force_stop_uses_systemctl_kill():
    text = SCRIPT.read_text()
    assert re.search(r"systemctl kill -s SIGKILL", text)
    # And it is inside force_stop_service, the only escalation path.
    seg = text.split("force_stop_service()", 1)[1]
    assert "systemctl kill" in seg
