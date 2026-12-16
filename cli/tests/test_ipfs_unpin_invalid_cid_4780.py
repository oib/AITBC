"""Pins for #4780: ``ipfs unpin`` of a malformed CID is a clean error.

Kubo answers ``pin/rm?arg=<malformed>`` with HTTP 500
``invalid path ...: path does not have enough components`` — the
argument never parses as an IPFS path, so it is not a pin-state
question at all. Before this fix the raw 500 warning, the
filesystem-index fallback warning and ``CID not found`` all printed.

The classification is deliberately narrow: only Kubo's arg-parse
refusal shape (``invalid path`` / ``invalid cid`` in the error body)
raises ``_KuboInvalidCIDError``. A *valid* CID that Kubo cannot pin
still flows through the conservative pin/ls confirm (#4762) and the
``is not pinned`` reading (#4768) — unknown states keep warning.
"""

from __future__ import annotations

import json
from typing import Any, cast
from unittest.mock import MagicMock, patch

import pytest
import requests
from click.testing import CliRunner

from aitbc_cli.commands import ipfs as ipfs_mod
from aitbc_cli.commands.ipfs import ipfs


@pytest.fixture
def isolated_ipfs_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(ipfs_mod, "IPFS_DIR", tmp_path)
    return tmp_path


def _json_response(payload: dict, status: int = 200):
    r = MagicMock()
    r.status_code = status
    r.json.return_value = payload
    r.raise_for_status.return_value = None
    return r


def _http_error_response(payload: dict | None = None, status: int = 500):
    r = MagicMock()
    r.status_code = status
    r.json.return_value = payload or {}
    r.text = json.dumps(payload or {})
    err = requests.HTTPError(f"{status} Server Error")
    err.response = r
    r.raise_for_status.side_effect = err
    return r


class TestUnpinMalformedCID:
    CID = "QmUnknownCidDoesNotExist11111111111111111111111"

    def _run_unpin(self, posts: list):
        with (
            patch.object(ipfs_mod, "resolve_ipfs_api", return_value="http://kubo:5001"),
            patch.object(ipfs_mod.requests, "post", side_effect=posts) as post_mock,
        ):
            result = CliRunner().invoke(ipfs, ["unpin", "--cid", self.CID])
            return result, post_mock

    @staticmethod
    def _result_json(result) -> dict[str, Any]:
        # Warnings are also {"success": ...} JSON on the mixed stream —
        # the command's final payload is the LAST such line.
        line = [ln for ln in result.output.splitlines() if ln.startswith('{"success"')][-1]
        return cast(dict[str, Any], json.loads(line))

    @staticmethod
    def _all_text(result) -> str:
        return f"{result.output}{result.stderr or ''}"

    def test_invalid_path_500_is_clean_invalid_cid(self, isolated_ipfs_dir):
        """The reported repro: pin/rm 500 'invalid path ... enough
        components' → clean Invalid CID error, no raw 500, no fallback."""
        posts = [
            _http_error_response(
                {"Message": f"invalid path '{self.CID}': path does not have enough components", "Type": "error"},
                status=500,
            ),
        ]
        result, post_mock = self._run_unpin(posts)
        assert result.exit_code != 0
        out = self._result_json(result)
        assert out["success"] is False
        assert "Invalid CID" in out["error"]
        assert self.CID in out["error"]
        text = self._all_text(result)
        assert "500 Server Error" not in text
        assert "Kubo unpin failed" not in text
        assert "filesystem index" not in text
        assert "CID not found" not in text
        # pin/ls is never consulted — the arg never parsed.
        assert post_mock.call_count == 1

    def test_invalid_cid_message_shape_also_classified(self, isolated_ipfs_dir):
        """Kubo's 'invalid cid' phrasing takes the same clean path."""
        posts = [
            _http_error_response({"Message": f"invalid cid '{self.CID}'", "Type": "error"}, status=500),
        ]
        result, _ = self._run_unpin(posts)
        assert result.exit_code != 0
        assert "Invalid CID" in self._result_json(result)["error"]

    def test_non_json_invalid_path_body_classified(self, isolated_ipfs_dir):
        """A plain-text Kubo error body still matches the shape."""
        r = MagicMock()
        r.status_code = 500
        r.text = f"Error: invalid path '{self.CID}': not enough components"
        r.json.side_effect = ValueError("no json")
        err = requests.HTTPError("500 Server Error")
        err.response = r
        r.raise_for_status.side_effect = err
        result, _ = self._run_unpin([r])
        assert result.exit_code != 0
        assert "Invalid CID" in self._result_json(result)["error"]


class TestConservativeDirectionPreserved:
    """#4768's caution: valid unpinned CIDs and unknown states must keep
    the conservative pin-state handling — the invalid-CID branch only
    fires on Kubo's arg-parse refusal."""

    CID = "QmValidButUnpinned000000000000000000000000000000000000"

    def _run_unpin(self, posts: list):
        with (
            patch.object(ipfs_mod, "resolve_ipfs_api", return_value="http://kubo:5001"),
            patch.object(ipfs_mod.requests, "post", side_effect=posts),
        ):
            return CliRunner().invoke(ipfs, ["unpin", "--cid", self.CID])

    @staticmethod
    def _result_json(result) -> dict[str, Any]:
        # Warnings are also {"success": ...} JSON on the mixed stream —
        # the command's final payload is the LAST such line.
        line = [ln for ln in result.output.splitlines() if ln.startswith('{"success"')][-1]
        return cast(dict[str, Any], json.loads(line))

    @staticmethod
    def _all_text(result) -> str:
        return f"{result.output}{result.stderr or ''}"

    def test_valid_unpinned_cid_still_clean_not_pinned(self, isolated_ipfs_dir):
        """pin/rm 500 + pin/ls 500 'is not pinned' → 'not pinned', unchanged."""
        posts = [
            _http_error_response({"Message": "pin/rm: not pinned", "Type": "error"}, status=500),
            _http_error_response({"Message": f"path '{self.CID}' is not pinned", "Type": "error"}, status=500),
        ]
        result = self._run_unpin(posts)
        assert result.exit_code != 0
        out = self._result_json(result)
        assert out["success"] is False
        assert "not pinned" in out["error"]
        assert "Invalid CID" not in out["error"]
        assert "500 Server Error" not in self._all_text(result)

    def test_pin_ls_invalid_path_stays_conservative(self, isolated_ipfs_dir):
        """pin/rm fails generically; pin/ls answers 'invalid path' — that
        is NOT a not-pinned answer, so the conservative warning stands."""
        posts = [
            _http_error_response({"Message": "internal error", "Type": "error"}, status=500),
            _http_error_response({"Message": "invalid path 'x'", "Type": "error"}, status=500),
        ]
        result = self._run_unpin(posts)
        assert result.exit_code != 0
        assert "Kubo unpin failed" in self._all_text(result)
        assert "Invalid CID" not in self._result_json(result)["error"]

    def test_genuine_rm_failure_still_warns(self, isolated_ipfs_dir):
        """pin/rm 500 'internal error' + CID still pinned → warning path."""
        posts = [
            _http_error_response({"Message": "internal error", "Type": "error"}, status=500),
            _json_response({"Keys": {f"/ipfs/{self.CID}": {"Type": "pin"}}}),
        ]
        result = self._run_unpin(posts)
        assert result.exit_code != 0
        assert "Kubo unpin failed" in self._all_text(result)
