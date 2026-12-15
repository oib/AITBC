"""Tests for scripts/deployment/deploy-manifest.py (DEPLOY-MANIFEST-SIGN-1).

Fixtures only: throwaway artifact files in tmp_path — never real deploy
artifacts, never a key. The create tool must hash the artifact itself,
refuse self-inconsistent tar-gz tree digests, and write atomically without
reading any key material.
"""

import hashlib
import importlib.util
import json
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
CREATE = REPO_ROOT / "scripts" / "deployment" / "deploy-manifest.py"

COMMIT = "a" * 40
TREE = "b" * 64
TREE2 = "c" * 64


def _load(path, name):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def tool():
    return _load(CREATE, "deploy_manifest")


@pytest.fixture()
def artifact(tmp_path):
    p = tmp_path / "deploy.tar.gz"
    p.write_bytes(b"fake-tar-bytes" * 100)
    return p


def _argv(tmp_path, artifact_path=None, out="m.json", **over):
    argv = [
        "--repository",
        "oib/aitbc",
        "--commit",
        over.get("commit", COMMIT),
        "--deploy-mode",
        over.get("mode", "archive-overlay"),
        "--target-scope",
        over.get("scope", "sandbox-test"),
        "--tree-expected",
        over.get("expected", TREE),
        "--out",
        str(tmp_path / out),
    ]
    if over.get("artifact_kind") != "none":
        if artifact_path is not None:
            argv += ["--artifact", str(artifact_path)]
    if over.get("tree_artifact", True):
        argv += ["--tree-artifact", over.get("tree_artifact_value", TREE)]
    for host in over.get("hosts", ["aitbc-test-hub"]):
        argv += ["--target-host", host]
    if over.get("base"):
        argv += ["--base", over["base"]]
    return argv


def test_create_tar_gz_hashes_artifact(tool, tmp_path, artifact):
    out = tmp_path / "m.json"
    rc = tool.main(_argv(tmp_path, artifact))
    assert rc == 0
    m = json.loads(out.read_text())
    assert m["format"] == "aitbc-deploy-manifest/v1"
    assert m["repository"] == "oib/aitbc"
    assert m["commit"] == COMMIT
    assert m["deploy"] == {"mode": "archive-overlay", "base": None}
    assert m["target"] == {"scope": "sandbox-test", "hosts": ["aitbc-test-hub"]}
    assert m["tree"] == {"algorithm": "aitbc-tree-sync/v1", "artifact": TREE, "expected": TREE}
    data = artifact.read_bytes()
    assert m["artifact"] == {
        "kind": "tar-gz",
        "path": "deploy.tar.gz",
        "sha256": hashlib.sha256(data).hexdigest(),
        "bytes": len(data),
    }
    assert m["signature"] == ""
    assert "signature_note" in m


def test_create_git_commit_needs_no_artifact(tool, tmp_path):
    out = tmp_path / "m.json"
    rc = tool.main(_argv(tmp_path, None, mode="git-commit", tree_artifact=False))
    assert rc == 0
    m = json.loads(out.read_text())
    assert m["artifact"] == {"kind": "git-commit"}
    assert m["tree"]["artifact"] is None
    assert m["tree"]["expected"] == TREE


def test_create_git_bundle_hashes_bundle(tool, tmp_path):
    bundle = tmp_path / "repo.bundle"
    bundle.write_bytes(b"git bundle bytes")
    rc = tool.main(_argv(tmp_path, bundle, mode="git-bundle"))
    assert rc == 0
    m = json.loads((tmp_path / "m.json").read_text())
    assert m["artifact"]["kind"] == "git-bundle"
    assert m["artifact"]["sha256"] == hashlib.sha256(b"git bundle bytes").hexdigest()


def test_tar_gz_tree_artifact_must_equal_expected(tool, tmp_path, artifact, capsys):
    rc = tool.main(_argv(tmp_path, artifact, tree_artifact_value=TREE2))
    assert rc == 2
    assert "tree.artifact" in capsys.readouterr().err


def test_tar_gz_requires_tree_artifact(tool, tmp_path, artifact, capsys):
    rc = tool.main(_argv(tmp_path, artifact, tree_artifact=False))
    assert rc == 2
    assert "tree-artifact" in capsys.readouterr().err


def test_archive_overlay_requires_artifact_file(tool, tmp_path, capsys):
    rc = tool.main(_argv(tmp_path, None))
    assert rc == 2
    assert "--artifact is required" in capsys.readouterr().err


def test_git_commit_refuses_artifact_file(tool, tmp_path, artifact, capsys):
    rc = tool.main(_argv(tmp_path, artifact, mode="git-commit", tree_artifact=False))
    assert rc == 2
    assert "--artifact is only valid" in capsys.readouterr().err


@pytest.mark.parametrize("bad_commit", ["xyz", "a" * 39, "a" * 41, "0x" + "a" * 40 + "ff"])
def test_bad_commit_refused(tool, tmp_path, artifact, capsys, bad_commit):
    rc = tool.main(_argv(tmp_path, artifact, commit=bad_commit))
    assert rc == 2
    assert "--commit" in capsys.readouterr().err


def test_commit_0x_prefix_accepted_and_normalized(tool, tmp_path, artifact):
    rc = tool.main(_argv(tmp_path, artifact, commit="0x" + COMMIT))
    assert rc == 0
    assert json.loads((tmp_path / "m.json").read_text())["commit"] == COMMIT


def test_bad_tree_expected_refused(tool, tmp_path, artifact, capsys):
    rc = tool.main(_argv(tmp_path, artifact, expected="not-hex"))
    assert rc == 2
    assert "tree-expected" in capsys.readouterr().err


def test_refuses_overwrite(tool, tmp_path, artifact):
    assert tool.main(_argv(tmp_path, artifact)) == 0
    rc = tool.main(_argv(tmp_path, artifact))
    assert rc == 2


def test_atomic_write_failure_preserves_old(tool, tmp_path, artifact, monkeypatch):
    """A crash mid-write must not leave a torn manifest or lose the original."""
    out = tmp_path / "m.json"
    assert tool.main(_argv(tmp_path, artifact)) == 0
    before = out.read_bytes()

    def boom(_fd):
        raise OSError("ENOSPC")

    # second create to a *different* name still exercises the same path;
    # for overwrite-refusal the atomic path is only reached on fresh names,
    # so simulate failure on a fresh create and assert no file appears.
    monkeypatch.setattr(tool.os, "fsync", boom)
    out2 = tmp_path / "m2.json"
    rc = tool.main(_argv(tmp_path, artifact, out="m2.json"))
    assert rc == 2
    assert not out2.exists()
    assert out.read_bytes() == before
