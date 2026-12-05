"""#4062 (AUDIT-SYSTEMD-HARDENING-DEEPEN-1): core units carry
``RestrictAddressFamilies``.

``systemd-analyze security`` rates the core ``aitbc-*`` units Medium
(5.6-5.7). Every app unit already ran unprivileged with
``SystemCallFilter=@system-service`` + ``SystemCallArchitectures=native``;
the missing piece was address-family restriction. Each long-running app
unit now whitelists ``AF_UNIX AF_INET AF_INET6`` — the exact surface the
services use (TCP/UDP clients and servers, unix-socket IPC for
systemctl/systemd-creds/nvidia, localhost RPC). Subprocess children were
audited before whitelisting: ``nvidia-smi``, ``ffmpeg``, ``systemctl
show``, ``systemd-creds decrypt`` and the ``aitbc`` CLI all stay inside
those three families.

Exclusions are deliberate, pinned here so widening them is a conscious
change:

- ``aitbc-island-ipfs.service`` — the unit supervises a Kubo (Go)
  daemon; Go's net stack can open ``AF_NETLINK`` sockets for interface
  enumeration, so the three-family whitelist is unproven there. It stays
  unrestricted until verified on a live island host.
- ``scripts/`` maintenance oneshots (backup, load-secrets, recovery)
  are out of scope — they run outside the steady-state service surface.
"""

from __future__ import annotations

from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
APP_UNIT_GLOB = "apps/*/aitbc-*.service"

REQUIRED_FAMILIES = {"AF_UNIX", "AF_INET", "AF_INET6"}

# Units deliberately left without RestrictAddressFamilies — see docstring.
EXEMPT_UNITS = {
    "apps/ipfs/aitbc-island-ipfs.service",
}


def _raf_families(text: str) -> set[str]:
    for line in text.splitlines():
        if line.startswith("RestrictAddressFamilies="):
            return set(line.split("=", 1)[1].split())
    return set()


def test_every_app_unit_restricts_address_families() -> None:
    units = sorted(REPO_ROOT.glob(APP_UNIT_GLOB))
    assert units, "no aitbc-*.service files found under apps/"
    missing = []
    for unit in units:
        rel = unit.relative_to(REPO_ROOT).as_posix()
        if rel in EXEMPT_UNITS:
            continue
        families = _raf_families(unit.read_text())
        if not REQUIRED_FAMILIES <= families:
            missing.append(f"{rel}: {sorted(families) or 'no RestrictAddressFamilies'}")
    assert not missing, "units missing AF_UNIX/AF_INET/AF_INET6 whitelist:\n" + "\n".join(missing)


def test_exempt_units_stay_exempt() -> None:
    """The exemption list must not silently grow: every exempt unit still
    lacks the directive, and no other unit is exempt."""
    for rel in EXEMPT_UNITS:
        unit = REPO_ROOT / rel
        assert unit.exists(), f"exempt unit missing: {rel}"
        assert not _raf_families(unit.read_text()), f"{rel} gained RestrictAddressFamilies — remove it from EXEMPT_UNITS"


def test_no_unit_restricts_to_empty_or_deny_only() -> None:
    """A ``RestrictAddressFamilies=~AF_INET`` deny-list or an empty value
    would not provide the whitelist contract this row pins."""
    for unit in sorted(REPO_ROOT.glob(APP_UNIT_GLOB)):
        for line in unit.read_text().splitlines():
            if line.startswith("RestrictAddressFamilies="):
                value = line.split("=", 1)[1].strip()
                assert value and not value.startswith("~"), f"{unit.name}: bad RestrictAddressFamilies value {value!r}"
