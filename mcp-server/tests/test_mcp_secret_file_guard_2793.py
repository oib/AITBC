"""AUDIT-EDGE-MCP-SECRET-FILE-READ (#2793) / allowlist (#4155):
``_read_secret_file`` reads a caller-named path on the MCP host — a
confused-deputy read of ``~/.ssh/id_rsa``, ``~/.git-credentials``, a wallet
file or a service env forwards the content to the node's market service.

#4155 replaced the #2793 denylist with the allowlist that row asked for:
only paths resolving under ``AITBC_MCP_SECRETS_DIR`` are read (unset refuses
everything). The credential-store denylist stays as a second layer — these
tests pin that it still fires for credential shapes inside the allowed
directory, and that reads stay size-capped.
"""

import json
import sys
from pathlib import Path

import pytest

MCP_SERVER_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(MCP_SERVER_DIR))

import aitbc_mcp_rpc_tools as rpc_tools


@pytest.fixture
def secrets_dir(tmp_path, monkeypatch):
    """A configured secrets directory plus a file inside it."""
    directory = tmp_path / "mcp-secrets"
    directory.mkdir()
    monkeypatch.setenv("AITBC_MCP_SECRETS_DIR", str(directory))
    return directory


def test_read_secret_file_refuses_ssh_key_inside_secrets_dir(secrets_dir):
    key = secrets_dir / ".ssh" / "id_rsa"
    key.parent.mkdir()
    key.write_text("PRIVATE KEY MATERIAL")
    content, error = rpc_tools._read_secret_file(str(key))
    assert content is None
    assert "refusing" in error


def test_read_secret_file_refuses_denied_name_inside_secrets_dir(secrets_dir):
    cred = secrets_dir / "id_ed25519"
    cred.write_text("PRIVATE KEY MATERIAL")
    content, error = rpc_tools._read_secret_file(str(cred))
    assert content is None
    assert "refusing" in error


def test_read_secret_file_refuses_aws_shape_under_home_secrets_dir(tmp_path, monkeypatch):
    """A secrets dir under $HOME does not launder ~/.aws-style paths: the
    denylist's home-relative check still fires."""
    home = tmp_path / "home"
    directory = home / "secrets"
    (directory / ".aws").mkdir(parents=True)
    (directory / ".aws" / "credentials").write_text("[default]")
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    monkeypatch.setenv("AITBC_MCP_SECRETS_DIR", str(directory))
    content, error = rpc_tools._read_secret_file(str(directory / ".aws" / "credentials"))
    assert content is None
    assert "refusing" in error


def test_read_secret_file_allows_operator_secret(secrets_dir):
    secret = secrets_dir / "rental-secret"
    secret.write_text("s3cr3t-value\n")
    content, error = rpc_tools._read_secret_file(str(secret))
    assert error is None
    assert content == "s3cr3t-value"


def test_read_secret_file_refuses_oversized(secrets_dir):
    big = secrets_dir / "big-secret"
    big.write_bytes(b"x" * (rpc_tools._SECRET_FILE_MAX_BYTES + 1))
    content, error = rpc_tools._read_secret_file(str(big))
    assert content is None
    assert "exceeds" in error


def test_ipfs_rental_token_tool_surfaces_refusal(tmp_path, monkeypatch):
    directory = tmp_path / "mcp-secrets"
    directory.mkdir()
    monkeypatch.setenv("AITBC_MCP_SECRETS_DIR", str(directory))
    outside = tmp_path / "not-a-secret"
    outside.write_text("value")
    out = json.loads(rpc_tools.get_ipfs_rental_token(access_key="ak", access_secret_file=str(outside), role="hub"))
    assert "refusing" in out.get("error", "")
