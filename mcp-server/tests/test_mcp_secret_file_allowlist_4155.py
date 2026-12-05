"""#4155 pins: ``_read_secret_file`` is an allowlist, not a denylist.

#2793 shipped a denylist of credential-shaped paths; the audit showed AITBC's
own secrets — ``/var/lib/aitbc/wallets/*``, ``/etc/aitbc/*.env``,
``~/.aitbc/*`` — all passed it, and ``get_ipfs_rental_token`` (annotated
read-only, no confirm) forwarded the content to a caller-named host.

The guard now requires the resolved path to sit under
``AITBC_MCP_SECRETS_DIR`` (unset refuses everything), refuses symlink
escapes via ``resolve()``, keeps the 64 KB cap, and keeps the #2793
denylist as a second layer. ``get_ipfs_rental_token`` is no longer
annotated read-only.
"""

import ast
import sys
from pathlib import Path

import pytest

MCP_SERVER_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(MCP_SERVER_DIR))

import aitbc_mcp_rpc_tools as rpc_tools


def test_unset_secrets_dir_refuses_everything(tmp_path, monkeypatch):
    monkeypatch.delenv("AITBC_MCP_SECRETS_DIR", raising=False)
    secret = tmp_path / "anything"
    secret.write_text("value")
    content, error = rpc_tools._read_secret_file(str(secret))
    assert content is None
    assert "AITBC_MCP_SECRETS_DIR" in error


def test_empty_secrets_dir_refuses_everything(tmp_path, monkeypatch):
    monkeypatch.setenv("AITBC_MCP_SECRETS_DIR", "   ")
    secret = tmp_path / "anything"
    secret.write_text("value")
    content, error = rpc_tools._read_secret_file(str(secret))
    assert content is None
    assert "AITBC_MCP_SECRETS_DIR" in error


@pytest.mark.parametrize(
    "secret_path",
    [
        "/var/lib/aitbc/wallets/hub.json",
        "/etc/aitbc/aitbc-coordinator-api.env",
        "~/.aitbc/wallets/hub.json",
        "~/.aitbc/keystore.json",
    ],
)
def test_aitbc_secret_locations_refused(tmp_path, monkeypatch, secret_path):
    """The audit's named misses: server wallet dir, service env files and
    ~/.aitbc keystores are all outside the secrets dir."""
    directory = tmp_path / "mcp-secrets"
    directory.mkdir()
    monkeypatch.setenv("AITBC_MCP_SECRETS_DIR", str(directory))
    error = rpc_tools._secret_file_allowed(Path(secret_path).expanduser())
    assert error is not None
    assert "refusing" in error


def test_file_under_secrets_dir_is_read(tmp_path, monkeypatch):
    directory = tmp_path / "mcp-secrets"
    directory.mkdir()
    secret = directory / "rental-secret"
    secret.write_text("s3cr3t\n")
    monkeypatch.setenv("AITBC_MCP_SECRETS_DIR", str(directory))
    content, error = rpc_tools._read_secret_file(str(secret))
    assert error is None
    assert content == "s3cr3t"


def test_nested_file_under_secrets_dir_is_read(tmp_path, monkeypatch):
    directory = tmp_path / "mcp-secrets"
    (directory / "ipfs").mkdir(parents=True)
    secret = directory / "ipfs" / "rental-token.json"
    secret.write_text('{"access_key": "ak"}')
    monkeypatch.setenv("AITBC_MCP_SECRETS_DIR", str(directory))
    content, error = rpc_tools._read_secret_file(str(secret))
    assert error is None
    assert "access_key" in content


def test_symlink_escape_is_refused(tmp_path, monkeypatch):
    """A symlink inside the secrets dir pointing outside resolves outside —
    the resolved path is what is checked."""
    directory = tmp_path / "mcp-secrets"
    directory.mkdir()
    outside = tmp_path / "wallet.json"
    outside.write_text('{"key": "material"}')
    link = directory / "token.json"
    link.symlink_to(outside)
    monkeypatch.setenv("AITBC_MCP_SECRETS_DIR", str(directory))
    content, error = rpc_tools._read_secret_file(str(link))
    assert content is None
    assert "refusing" in error


def test_symlinked_secrets_dir_itself_is_allowed(tmp_path, monkeypatch):
    """The secrets dir may itself be a symlink — both sides resolve."""
    real = tmp_path / "real-secrets"
    real.mkdir()
    secret = real / "token"
    secret.write_text("value")
    link_dir = tmp_path / "secrets-link"
    link_dir.symlink_to(real, target_is_directory=True)
    monkeypatch.setenv("AITBC_MCP_SECRETS_DIR", str(link_dir))
    content, error = rpc_tools._read_secret_file(str(secret))
    assert error is None
    assert content == "value"


def test_sibling_prefix_dir_is_not_under_secrets_dir(tmp_path, monkeypatch):
    """``/secrets-evil`` must not pass for ``/secrets`` — is_relative_to is
    path-component aware, not string-prefix."""
    directory = tmp_path / "mcp-secrets"
    directory.mkdir()
    evil = tmp_path / "mcp-secrets-evil"
    evil.mkdir()
    secret = evil / "token"
    secret.write_text("value")
    monkeypatch.setenv("AITBC_MCP_SECRETS_DIR", str(directory))
    content, error = rpc_tools._read_secret_file(str(secret))
    assert content is None
    assert "refusing" in error


def test_get_ipfs_rental_token_is_not_read_only_hint():
    """The tool forwards local file content to a remote host — clients must
    not auto-approve it as a read."""
    source = (MCP_SERVER_DIR / "aitbc_mcp_rpc_tools.py").read_text()
    tree = ast.parse(source)
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name == "get_ipfs_rental_token":
            for dec in node.decorator_list:
                segment = ast.get_source_segment(source, dec) or ""
                assert "read_only_hint=False" in segment
                assert "read_only_hint=True" not in segment
            return
    raise AssertionError("get_ipfs_rental_token not found")
