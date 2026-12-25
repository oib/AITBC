"""#5291 pins — removing a key from an env file must not replace the inode.

update.sh step-4e moved consensus-signing keys out of blockchain.env with
``sed -i``. sed -i writes a temp file and renames it over the original: the
replacement carries the temp's fresh metadata, which under sudo is
root:root — the aitbc-owned, mode-600 env file became unreadable to the
services it configures, and node0's production validator crash-looped for
25 minutes until the ownership was repaired by hand.

Removal now goes through ``systemd-env.sh remove``, which writes the
filtered content through the EXISTING inode: owner, group, mode, xattrs and
hard links survive byte-for-byte, in any privilege mix, because nothing
about the file's metadata is ever rewritten.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
HELPER = REPO_ROOT / "scripts" / "utils" / "systemd-env.sh"
UPDATE_SH = REPO_ROOT / "scripts" / "deployment" / "update.sh"

ENV_BODY = """\
# a comment line
BLOCKCHAIN_MODE=hub
export PROPOSER_KEY=0xdeadbeef
  VALIDATOR_KEYS =0xcafe
PROPOSER_ID=0xABC
malformed = = = line
VALIDATOR_REMARK=not-the-key
"""


def _stat(file: Path) -> tuple[int, int]:
    st = file.stat()
    return st.st_ino, st.st_mode & 0o777


def _remove(file: Path, key: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["bash", str(HELPER), "remove", str(file), key],
        capture_output=True,
        text=True,
    )


def _write(tmp_path: Path, body: str = ENV_BODY) -> Path:
    f = tmp_path / "blockchain.env"
    f.write_text(body)
    os.chmod(f, 0o600)
    return f


def test_remove_preserves_inode_and_mode(tmp_path):
    f = _write(tmp_path)
    before = _stat(f)
    result = _remove(f, "PROPOSER_KEY")
    assert result.returncode == 0, result.stderr
    assert _stat(f) == before, "the inode or mode changed — the rename regression is back"


def test_remove_drops_every_assignment_of_the_key(tmp_path):
    f = _write(tmp_path)
    assert _remove(f, "PROPOSER_KEY").returncode == 0
    assert _remove(f, "VALIDATOR_KEYS").returncode == 0
    text = f.read_text()
    assert "PROPOSER_KEY" not in text  # the export-prefixed one is gone too
    assert "VALIDATOR_KEYS " not in text  # whitespace-around-= variant gone
    # everything else survives byte-for-byte — comments, other keys whose
    # name merely SHARES A PREFIX (VALIDATOR_REMARK), and malformed lines
    assert "VALIDATOR_REMARK=not-the-key" in text
    assert "malformed = = = line" in text
    assert "# a comment line" in text
    assert "PROPOSER_ID=0xABC" in text
    assert "BLOCKCHAIN_MODE=hub" in text


def test_remove_preserves_hardlinks(tmp_path):
    """A rename-based rewrite can never hold this pin regardless of what the
    inode allocator does: the linked sibling is a second directory entry for
    the SAME inode, so write-through keeps it in sync while any temp+rename
    leaves it pointing at the pre-edit content. (Bare inode-number comparison
    is not a reliable regression detector here: two removals in a row can
    free and reallocate the same inode number, false-passing the pin.)"""
    f = _write(tmp_path)
    link = tmp_path / "blockchain.env.hardlink"
    os.link(f, link)
    result = _remove(f, "PROPOSER_KEY")
    assert result.returncode == 0, result.stderr
    assert link.stat().st_ino == f.stat().st_ino, "the rewrite broke the hardlink — temp+rename is back"
    assert "PROPOSER_KEY" not in link.read_text()


def test_remove_refuses_a_non_key_pattern(tmp_path):
    f = _write(tmp_path)
    result = _remove(f, "KEY;rm")
    assert result.returncode == 2  # not a valid key — no regex injection surface


def test_remove_missing_file_is_a_noop(tmp_path):
    result = _remove(tmp_path / "absent.env", "PROPOSER_KEY")
    assert result.returncode == 0


def test_step4e_move_preserves_the_env_file_inode(tmp_path):
    """The end-to-end shape: step-4e moves the signing keys out of an
    aitbc-owned mode-600 blockchain.env — the file's inode and mode must be
    byte-identical afterwards, the keys must land in validator-secrets.env,
    and blockchain.env must no longer carry them."""
    # single-key fixture: exactly one removal runs, so exactly one temp file
    # is created while the original still exists — the allocator cannot hand
    # the freed inode number back (that artifact needs two creates interleaved
    # with a free, see the hardlink pin's comment), and the inode comparison
    # below is airtight for this shape.
    blockchain_env = _write(tmp_path, "BLOCKCHAIN_MODE=hub\nexport PROPOSER_KEY=0xdeadbeef\nPROPOSER_ID=0xABC\n")
    before = _stat(blockchain_env)
    script = f"""
        source {UPDATE_SH}
        AITBC_SECRETS_ENV={tmp_path}/blockchain-secrets.env
        AITBC_VALIDATOR_SECRETS_ENV={tmp_path}/validator-secrets.env
        BLOCKCHAIN_ENV_FILE={blockchain_env}
        NODE_ENV_FILE={tmp_path}/node.env
        ensure_validator_secrets_scope
    """
    env = {**os.environ, "AITBC_ROOT": str(REPO_ROOT)}
    result = subprocess.run(["bash", "-c", script], capture_output=True, text=True, env=env)
    assert result.returncode == 0, result.stderr
    assert _stat(blockchain_env) == before, "step-4e replaced the env file's inode — the #5291 regression"
    validator_env = (tmp_path / "validator-secrets.env").read_text()
    assert "PROPOSER_KEY=0xdeadbeef" in validator_env
    remaining = blockchain_env.read_text()
    assert "PROPOSER_KEY" not in remaining
    assert "PROPOSER_ID=0xABC" in remaining
