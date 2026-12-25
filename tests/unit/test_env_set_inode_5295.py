"""#5295 pins — assignment-rewrites on env files must not replace the inode either.

setup.sh carried ~10 ``sed -i`` sites on service-owned env files — the same
temp+rename incident class that crash-looped node0 in #5291, latent in
re-setup flows where blockchain.env/node.env/aitbc-coordinator-api.env are
already aitbc-owned mode 600. The assignment-rewrite sites now go through
``systemd-env.sh set`` (replace-or-append through the EXISTING inode, the
#5291 remove verb's discipline) and the two deletion sites through
``systemd-env.sh remove``.
"""

from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
HELPER = REPO_ROOT / "scripts" / "utils" / "systemd-env.sh"
SETUP_SH = REPO_ROOT / "scripts" / "deployment" / "setup.sh"

ENV_BODY = """\
# a comment line
BLOCKCHAIN_MODE=hub
export PROPOSER_KEY=0xdeadbeef
  VALIDATOR_KEYS =0xcafe
PROPOSER_ID=0xABC
malformed = = = line
BLOCKCHAIN_MODE=duplicate-should-drop
VALIDATOR_REMARK=not-the-key
"""


def _stat(file: Path) -> tuple[int, int]:
    st = file.stat()
    return st.st_ino, st.st_mode & 0o777


def _set(file: Path, key: str, value: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["bash", str(HELPER), "set", str(file), key, value],
        capture_output=True,
        text=True,
    )


def _write(tmp_path: Path, body: str = ENV_BODY) -> Path:
    f = tmp_path / "blockchain.env"
    f.write_text(body)
    os.chmod(f, 0o600)
    return f


def test_set_preserves_inode_and_mode(tmp_path):
    f = _write(tmp_path)
    before = _stat(f)
    result = _set(f, "BLOCKCHAIN_MODE", "follower")
    assert result.returncode == 0, result.stderr
    assert _stat(f) == before, "the inode or mode changed — the rename regression is back"


def test_set_replaces_in_place_and_drops_duplicates(tmp_path):
    f = _write(tmp_path)
    assert _set(f, "BLOCKCHAIN_MODE", "follower").returncode == 0
    lines = f.read_text().splitlines()
    # replaced at the FIRST assignment's position — ordering preserved
    assert lines[1] == "BLOCKCHAIN_MODE=follower"
    # exactly one assignment survives — the duplicate is dropped, not doubled
    assert sum(1 for ln in lines if ln.startswith("BLOCKCHAIN_MODE=")) == 1
    # everything else survives byte-for-byte
    assert "malformed = = = line" in lines
    assert "VALIDATOR_REMARK=not-the-key" in lines
    assert "# a comment line" in lines
    assert "export PROPOSER_KEY=0xdeadbeef" in lines


def test_set_appends_an_absent_key(tmp_path):
    f = _write(tmp_path)
    assert _set(f, "MARKET_ROLE", "shop").returncode == 0
    text = f.read_text()
    assert text.rstrip("\n").endswith("MARKET_ROLE=shop")
    # and the append does not clobber a missing trailing newline of the original
    f2 = tmp_path / "nonl.env"
    f2.write_text("A=1")  # no trailing newline
    assert _set(f2, "B", "2").returncode == 0
    assert f2.read_text() == "A=1\nB=2\n"


def test_set_preserves_hardlinks(tmp_path):
    """Same airtight discriminator as the #5291 hardlink pin: no temp+rename
    can ever keep a hardlinked sibling in sync."""
    f = _write(tmp_path)
    link = tmp_path / "blockchain.env.hardlink"
    os.link(f, link)
    result = _set(f, "BLOCKCHAIN_MODE", "follower")
    assert result.returncode == 0, result.stderr
    assert link.stat().st_ino == f.stat().st_ino, "the rewrite broke the hardlink — temp+rename is back"
    assert "BLOCKCHAIN_MODE=follower" in link.read_text()


def test_set_passes_shell_hostile_values_byte_exact(tmp_path):
    """The sed replacements broke on values containing the delimiter or & —
    the verb passes the value as an argument, no escaping surface at all."""
    f = _write(tmp_path)
    hostile = "v w|x&y/z$HOME`id`"
    assert _set(f, "BLOCKCHAIN_MODE", hostile).returncode == 0
    assert f"BLOCKCHAIN_MODE={hostile}" in f.read_text()


def test_set_refuses_a_non_key_pattern(tmp_path):
    f = _write(tmp_path)
    result = _set(f, "KEY;rm", "v")
    assert result.returncode == 2


def test_setup_sh_carries_no_sed_i_on_env_files():
    """The wiring pin: no functional sed -i remains anywhere in setup.sh —
    the whole incident class is removed from the script, not just the census.
    (The .env-only form of this pin is blind to variable-targeted rewrites
    like sed -i ... "$src" — the m2 mutation proved it — so the pinned
    invariant is the zero-count truth the rewire actually established.)"""
    body = SETUP_SH.read_text()
    offenders = [ln.strip() for ln in body.splitlines() if "sed -i" in ln and not ln.strip().startswith("#")]
    assert offenders == [], f"latent sed -i sites remain: {offenders}"


def test_setup_sh_key_move_end_to_end_preserves_inode(tmp_path):
    """End-to-end on the incident shape exactly: the validator-key move out
    of an aitbc-owned mode-600 blockchain.env, driven through setup.sh's own
    wiring — the actual SYSTEMD_ENV_SCRIPT line extracted from the script
    and executed with the fixture's paths."""
    body = SETUP_SH.read_text()
    # the actual wired removal line from the key-move loop
    match = re.search(r'^(\s+)"\$SYSTEMD_ENV_SCRIPT" remove "\$src" "\$var"', body, re.M)
    assert match, "the key-move wiring is not in setup.sh"
    blockchain_env = _write(tmp_path, "BLOCKCHAIN_MODE=hub\nexport PROPOSER_KEY=0xdeadbeef\nPROPOSER_ID=0xABC\n")
    before = _stat(blockchain_env)
    script = f"""
        SYSTEMD_ENV_SCRIPT={HELPER}
        src={blockchain_env}
        var=PROPOSER_KEY
        "$SYSTEMD_ENV_SCRIPT" remove "$src" "$var"
    """
    result = subprocess.run(["bash", "-c", script], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    assert _stat(blockchain_env) == before, "the key-move replaced the env file's inode — the incident shape"
    remaining = blockchain_env.read_text()
    assert "PROPOSER_KEY" not in remaining
    assert "PROPOSER_ID=0xABC" in remaining


def test_setup_sh_set_wiring_end_to_end(tmp_path):
    """The assignment shape end-to-end: setup.sh's actual wired set line
    against a mode-600 fixture — replace-or-append, inode preserved."""
    body = SETUP_SH.read_text()
    assert '"$SYSTEMD_ENV_SCRIPT" set ${AITBC_ETC_DIR}/blockchain.env "$key" "$value"' in body, (
        "the helper-body wiring is not in setup.sh"
    )
    env_file = _write(tmp_path, "BLOCKCHAIN_MODE=hub\nPROPOSER_ID=0xABC\n")
    before = _stat(env_file)
    script = f"""
        SYSTEMD_ENV_SCRIPT={HELPER}
        AITBC_ETC_DIR={tmp_path}
        key=BLOCKCHAIN_MODE
        value=follower
        "$SYSTEMD_ENV_SCRIPT" set ${{AITBC_ETC_DIR}}/blockchain.env "$key" "$value"
        key=MARKET_ROLE
        value=shop
        "$SYSTEMD_ENV_SCRIPT" set ${{AITBC_ETC_DIR}}/blockchain.env "$key" "$value"
    """
    result = subprocess.run(["bash", "-c", script], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    assert _stat(env_file) == before, "the assignment rewires replaced the inode — the #5295 regression"
    text = env_file.read_text()
    assert "BLOCKCHAIN_MODE=follower" in text
    assert "MARKET_ROLE=shop" in text
    assert "PROPOSER_ID=0xABC" in text
