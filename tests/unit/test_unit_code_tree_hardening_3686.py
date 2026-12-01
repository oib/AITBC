"""#3686 pins: the code tree must not be writable by service users.

``aitbc-miner.service`` (and 28 sibling units) ran ``ProtectSystem=full``
with ``ReadWritePaths=/opt/aitbc ...`` — ``full`` only mounts
/usr,/boot,/etc read-only, so /opt stayed writable and the service user
could rewrite every unit's code. All app units now run
``ProtectSystem=strict`` with ``ReadWritePaths`` limited to the runtime
state dirs, and ``update.sh`` enforces a root-owned checkout at deploy
time.
"""

from __future__ import annotations

import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
UPDATE_SH = REPO_ROOT / "scripts" / "deployment" / "update.sh"


def _service_files() -> list[Path]:
    return sorted((REPO_ROOT / "apps").rglob("*.service"))


def _directive(text: str, name: str) -> str:
    m = re.search(rf"(?m)^{name}=(.*)$", text)
    return m.group(1).strip() if m else ""


def test_no_unit_grants_opt_aitbc_write() -> None:
    offenders = []
    for path in _service_files():
        rw = _directive(path.read_text(), "ReadWritePaths")
        if "/opt/aitbc" in rw.split():
            offenders.append(str(path.relative_to(REPO_ROOT)))
    assert not offenders, f"units still grant /opt/aitbc write: {offenders}"


def test_all_app_units_run_protect_system_strict() -> None:
    offenders = []
    for path in _service_files():
        if "Type=oneshot" in path.read_text():
            continue
        if _directive(path.read_text(), "ProtectSystem") != "strict":
            offenders.append(str(path.relative_to(REPO_ROOT)))
    assert not offenders, f"app units not on ProtectSystem=strict: {offenders}"


def test_update_sh_hardens_code_tree_ownership() -> None:
    text = UPDATE_SH.read_text()
    assert "harden_code_tree_ownership" in text
    fn = re.search(r"harden_code_tree_ownership\(\) \{(.*?)\n\}", text, re.DOTALL)
    assert fn, "harden_code_tree_ownership() missing from update.sh"
    body = fn.group(1)
    assert "chown -R root:root" in body and "AITBC_ROOT" in body
    # The step must actually run in main(), between the venv sync and the
    # unit relink — a defined-but-uncalled helper hardens nothing.
    main_body = text[text.index("main() {") :]
    assert re.search(r"sync_venv \|\| exit 1\s*\n\s*harden_code_tree_ownership", main_body)
