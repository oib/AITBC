"""#3498 pins — ops-signer unit sandboxing.

The unit ran the socket-facing signer as root with every capability,
write access to all of ``/var/lib/aitbc`` and ``/run``, no UMask and no
syscall/namespace/device restrictions. Pins assert the hardened unit
file, the narrowed state dir, and the doc/config agreement.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from aitbc_ops_signer.config import Config

UNIT = Path(__file__).resolve().parents[1] / "aitbc-ops-signer.service"
REPO_ROOT = Path(__file__).resolve().parents[3]
# #3496 moved the state dir out of the aitbc-writable /var/lib/aitbc tree
# into the unit's root-only StateDirectory.
STATE_DIR = "/var/lib/aitbc-ops-signer"


def _service_section() -> str:
    text = UNIT.read_text()
    m = re.search(r"\[Service\](.*?)(?=\n\[|\Z)", text, re.S)
    assert m, "unit file has no [Service] section"
    return m.group(1)


def _directives() -> dict[str, str]:
    out: dict[str, str] = {}
    for line in _service_section().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, val = line.partition("=")
        out[key.strip()] = val.strip()
    return out


# --- capability bounding --------------------------------------------------------


def test_capability_bounding_set_is_minimal():
    caps = _directives().get("CapabilityBoundingSet", "")
    assert caps, "CapabilityBoundingSet missing"
    allowed = {"CAP_CHOWN", "CAP_DAC_OVERRIDE", "CAP_DAC_READ_SEARCH"}
    assert set(caps.split()) <= allowed
    # The dangerous set must be gone: no SYS_ADMIN, no ptrace, no module
    # loading, no net admin, no uid/gid switching.
    for banned in ("CAP_SYS_ADMIN", "CAP_SYS_PTRACE", "CAP_SYS_MODULE", "CAP_NET_ADMIN", "CAP_SETUID", "CAP_SETGID"):
        assert banned not in caps.split()


# --- write paths narrowed --------------------------------------------------------


def test_readwrite_paths_cover_only_state_dir_and_run():
    rw = _directives().get("ReadWritePaths", "")
    paths = set(rw.split())
    assert paths == {STATE_DIR, "/run"}, paths
    # The old broad grant is gone.
    assert "/var/lib/aitbc" not in paths
    assert "/var/lib/aitbc " not in rw


def test_chain_data_dir_is_inaccessible():
    inc = _directives().get("InaccessiblePaths", "")
    assert "/var/lib/aitbc/data" in inc.split()


def test_state_paths_live_under_state_dir():
    cfg = Config()
    assert cfg.ledger_path == f"{STATE_DIR}/ledger.db"
    assert cfg.audit_path == f"{STATE_DIR}/audit.log"
    # Both parents resolve inside the unit's writable state dir.
    assert Path(cfg.ledger_path).parent == Path(STATE_DIR)
    assert Path(cfg.audit_path).parent == Path(STATE_DIR)


# --- standard sandboxing set ------------------------------------------------------


@pytest.mark.parametrize(
    "directive",
    [
        "NoNewPrivileges=yes",
        "PrivateTmp=yes",
        "PrivateDevices=yes",
        "ProtectSystem=strict",
        "ProtectHome=yes",
        "ProtectKernelTunables=yes",
        "ProtectKernelModules=yes",
        "ProtectKernelLogs=yes",
        "ProtectClock=yes",
        "ProtectHostname=yes",
        "ProtectControlGroups=yes",
        "RestrictNamespaces=yes",
        "RestrictRealtime=yes",
        "RestrictSUIDSGID=yes",
        "LockPersonality=yes",
        "SystemCallFilter=@system-service",
        "SystemCallArchitectures=native",
        "RemoveIPC=yes",
        "UMask=0077",
        "RestrictAddressFamilies=AF_UNIX AF_INET AF_INET6",
    ],
)
def test_sandbox_directive_present(directive):
    d = _directives()
    key, _, val = directive.partition("=")
    assert d.get(key) == val, f"missing or wrong {directive}"


def test_root_is_still_deliberate():
    """The service must stay root — peercred admits uid 0 and the
    credential/wallet files are root-owned; test_unify_service_users
    pins the same decision."""
    assert _directives().get("User") == "root"


# --- docs agree --------------------------------------------------------------------


def test_state_dir_is_root_only_statedirectory():
    """#3496: the state dir must be a systemd StateDirectory outside the
    aitbc-writable /var/lib/aitbc tree — a subdirectory of an
    aitbc-owned parent can be renamed away by any service."""
    d = _directives()
    assert d.get("StateDirectory") == "aitbc-ops-signer"
    assert d.get("StateDirectoryMode") == "0700"


def test_docs_carry_state_dir_and_hardening_notes():
    runbook = (REPO_ROOT / "docs/ops/ops-signer-runbook.md").read_text()
    checklist = (REPO_ROOT / "docs/ops/ops-signer-install-checklist.md").read_text()
    for text in (runbook, checklist):
        assert f"OPS_LEDGER_PATH={STATE_DIR}/ledger.db" in text
        assert f"OPS_AUDIT_LOG={STATE_DIR}/audit.log" in text
    # The hub1 LXC drop-in reality is documented, not hidden.
    assert "zzz-lxc-service.conf" in runbook
    assert "NoNewPrivileges" in runbook
