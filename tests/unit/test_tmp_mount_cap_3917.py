"""#3917: pins for setup_tmp_mount_cap() in scripts/deployment/setup.sh.

The stock systemd tmp.mount sizes /tmp tmpfs at size=50% of host-visible
RAM. On nodes with less RAM than the host (containers) that ceiling can
exceed the node's own memory — node2 (24G RAM, no swap) ran with a
31.4G /tmp cap and OOMed on stale pytest basetemp. tmpfs pages are
unevictable, so the cap must stay well under RAM.
"""

import re
import subprocess
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
SETUP = (REPO / "scripts/deployment/setup.sh").read_text()


def _func(text: str, name: str) -> str:
    m = re.search(rf"^{re.escape(name)}\(\) \{{(.*?)^\}}", text, re.S | re.M)
    assert m, f"function {name} not found"
    return m.group(1)


BODY = "setup_tmp_mount_cap() {\n" + _func(SETUP, "setup_tmp_mount_cap") + "\n}\n"


def _run_cap(meminfo_kb: int, tmp_path: Path) -> Path:
    """Execute the real function body in bash with stubbed helpers."""
    tmp_path.mkdir(parents=True, exist_ok=True)
    meminfo = tmp_path / "meminfo"
    meminfo.write_text(f"MemTotal:    {meminfo_kb} kB\nMemFree: 1 kB\n")
    systemd_dir = tmp_path / "systemd"
    script = (
        "set -e\n"
        f"AITBC_MEMINFO={meminfo}\n"
        f"AITBC_SYSTEMD_DIR={systemd_dir}\n"
        "log() { :; }\n"
        "warning() { :; }\n"
        "systemctl() { :; }\n" + BODY + "\nsetup_tmp_mount_cap\n"
    )
    subprocess.run(["bash", "-c", script], check=True)
    dropins = list(systemd_dir.glob("tmp.mount.d/*.conf"))
    assert len(dropins) == 1, f"expected one drop-in, got {dropins}"
    return dropins[0]


def _size_gib(conf: Path) -> int:
    m = re.search(r"size=(\d+)G", conf.read_text())
    assert m, f"no size=NG option in {conf.read_text()!r}"
    return int(m.group(1))


def test_function_is_called_from_install_services():
    body = _func(SETUP, "install_services")
    assert "setup_tmp_mount_cap" in body


def test_dropin_overrides_stock_tmpfs_size(tmp_path):
    conf = _run_cap(24 * 1024 * 1024, tmp_path)  # 24G node -> capped at 8G
    text = conf.read_text()
    assert "[Mount]" in text
    # full stock option set preserved plus the cap — correct under both
    # replace and merge semantics for .mount Options=
    for opt in ("mode=1777", "strictatime", "nosuid", "nodev", "nr_inodes=1m"):
        assert opt in text, f"missing stock option {opt}"
    assert "size=50%" not in text
    assert _size_gib(conf) == 8


def test_cap_scales_with_ram_and_clamps(tmp_path):
    # 16G node -> half = 8G -> clamp ceiling 8G
    assert _size_gib(_run_cap(16 * 1024 * 1024, tmp_path / "a")) == 8
    # 3G hub -> half = 1G (integer GiB) -> floor 1G
    assert _size_gib(_run_cap(3 * 1024 * 1024, tmp_path / "b")) == 1
    # tiny 1G box -> half = 0 -> floor 1G
    assert _size_gib(_run_cap(1024 * 1024, tmp_path / "c")) == 1
    # huge 128G host -> half = 64G -> ceiling 8G
    assert _size_gib(_run_cap(128 * 1024 * 1024, tmp_path / "d")) == 8


def test_missing_meminfo_leaves_systemd_dir_untouched(tmp_path):
    systemd_dir = tmp_path / "systemd"
    script = (
        "set -e\n"
        f"AITBC_MEMINFO={tmp_path / 'nonexistent'}\n"
        f"AITBC_SYSTEMD_DIR={systemd_dir}\n"
        "log() { :; }\n"
        "warning() { :; }\n" + BODY + "\nsetup_tmp_mount_cap\n"
    )
    subprocess.run(["bash", "-c", script], check=True)
    assert not systemd_dir.exists()
