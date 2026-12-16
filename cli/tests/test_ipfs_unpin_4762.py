"""Pins for #4762: ``aitbc ipfs`` size honesty and clean unpin-of-unknown.

Two Game-2 S11 findings on the test mesh:

- ``upload`` reported Kubo's ``Size`` field — the dag cumulative size —
  which is ~8 bytes larger than the file on small uploads (36-byte file
  reported 44 while ``download`` truthfully reported 36). The reported
  size must be the stored byte count.
- ``unpin`` of a never-pinned CID surfaced Kubo's raw HTTP 500 plus a
  filesystem-index miss. Kubo's ``pin/rm`` 500 on an unpinned CID is a
  user-state answer — confirmed via ``pin/ls`` — and must produce a clean
  "not pinned" result with no warning noise.

#4768 extends the same path: Kubo >=0.43 answers ``pin/ls?arg=<unpinned>``
itself with HTTP 500 ``is not pinned`` — ``_ipfs_is_pinned`` must read that
body as a positive not-pinned answer.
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
    """A response whose raise_for_status raises an HTTPError carrying itself."""
    r = MagicMock()
    r.status_code = status
    r.json.return_value = payload or {}
    r.text = json.dumps(payload or {})
    err = requests.HTTPError(f"{status} Server Error")
    err.response = r
    r.raise_for_status.side_effect = err
    return r


class TestUploadSize:
    def test_upload_reports_file_bytes_not_dag_size(self, isolated_ipfs_dir, tmp_path):
        """Kubo Size=44 on a 36-byte file must not leak into data.size."""
        src = tmp_path / "finetune-run-042.weights"
        payload = b"x" * 36
        src.write_bytes(payload)

        add_resp = _json_response({"Hash": "QmUploaded", "Size": "44"})
        with (
            patch.object(ipfs_mod, "resolve_ipfs_api", return_value="http://kubo:5001"),
            patch.object(ipfs_mod, "_api_post", return_value=add_resp) as api_post,
        ):
            result = CliRunner().invoke(ipfs, ["upload", "--file", str(src), "--pin"])
        assert result.exit_code == 0, result.output
        data = json.loads(result.output)["data"]
        assert data["size"] == 36
        assert data["cid"] == "QmUploaded"
        # The kubo add call still went out pinned.
        assert api_post.call_args.kwargs["params"]["pin"] == "true"


class TestUnpinNotPinned:
    CID = "QmNeverPinned0000000000000000000000000000000000000"

    def _run_unpin(self, posts: list):
        """Drive ``ipfs unpin`` with a scripted requests.post sequence."""
        with (
            patch.object(ipfs_mod, "resolve_ipfs_api", return_value="http://kubo:5001"),
            patch.object(ipfs_mod.requests, "post", side_effect=posts),
        ):
            return CliRunner().invoke(ipfs, ["unpin", "--cid", self.CID])

    @staticmethod
    def _result_json(result) -> dict[str, Any]:
        """The ``{"success": ...}`` payload on stdout (warnings/Abort are stderr)."""
        line = next(line for line in result.output.splitlines() if line.startswith('{"success"'))
        return cast(dict[str, Any], json.loads(line))

    @staticmethod
    def _all_text(result) -> str:
        return f"{result.output}{result.stderr or ''}"

    def test_unknown_cid_is_clean_not_pinned(self, isolated_ipfs_dir):
        """pin/rm 500 + pin/ls empty → 'not pinned', no Kubo warning."""
        posts = [
            _http_error_response({"Message": "pin/rm: not pinned", "Type": "error"}, status=500),
            _json_response({"Keys": {}}),
        ]
        result = self._run_unpin(posts)
        assert result.exit_code != 0
        out = self._result_json(result)
        assert out["success"] is False
        assert "not pinned" in out["error"]
        assert "Kubo unpin failed" not in self._all_text(result)
        assert "500 Server Error" not in self._all_text(result)

    def test_still_pinned_failure_keeps_warning(self, isolated_ipfs_dir):
        """pin/rm fails while pin/ls still lists the CID → genuine failure."""
        posts = [
            _http_error_response({"Message": "internal error", "Type": "error"}, status=500),
            _json_response({"Keys": {f"/ipfs/{self.CID}": {"Type": "pin"}}}),
        ]
        result = self._run_unpin(posts)
        assert result.exit_code != 0
        assert "Kubo unpin failed" in self._all_text(result)

    def test_daemon_success_short_circuits(self, isolated_ipfs_dir):
        posts = [_json_response({})]
        result = self._run_unpin(posts)
        assert result.exit_code == 0, result.output
        out = self._result_json(result)
        assert out["success"] is True
        assert out["data"]["pinned"] is False

    def test_daemon_not_pinned_but_index_has_pin_unpins_index(self, isolated_ipfs_dir):
        """Mixed state: daemon never saw the pin but the fs index did."""
        (isolated_ipfs_dir / "index.json").write_text(json.dumps([{"cid": self.CID, "name": "x", "size": 1, "pinned": True}]))
        posts = [
            _http_error_response({"Message": "not pinned", "Type": "error"}, status=500),
            _json_response({"Keys": {}}),
        ]
        result = self._run_unpin(posts)
        assert result.exit_code == 0, result.output
        out = self._result_json(result)
        assert out["success"] is True
        index = json.loads((isolated_ipfs_dir / "index.json").read_text())
        assert index[0]["pinned"] is False

    def test_transport_failure_still_warns(self, isolated_ipfs_dir):
        """A non-HTTP failure never reaches the pin/ls confirmation."""
        posts = [requests.ConnectionError("refused")]
        result = self._run_unpin(posts)
        assert result.exit_code != 0
        assert "Kubo unpin failed" in self._all_text(result)


class TestUnpinKubo500PinLs:
    """#4768: Kubo >=0.43 answers ``pin/ls?arg=<unpinned>`` with HTTP 500
    ``{"Message": "path '<cid>' is not pinned"}`` — the tri-state must read
    that as a positive not-pinned answer, not an unknown pin state."""

    CID = "QmKubo500NotPinned00000000000000000000000000000000000"

    def _run_unpin(self, posts: list):
        with (
            patch.object(ipfs_mod, "resolve_ipfs_api", return_value="http://kubo:5001"),
            patch.object(ipfs_mod.requests, "post", side_effect=posts),
        ):
            return CliRunner().invoke(ipfs, ["unpin", "--cid", self.CID])

    @staticmethod
    def _result_json(result) -> dict[str, Any]:
        line = next(line for line in result.output.splitlines() if line.startswith('{"success"'))
        return cast(dict[str, Any], json.loads(line))

    @staticmethod
    def _all_text(result) -> str:
        return f"{result.output}{result.stderr or ''}"

    def test_pin_ls_500_is_not_pinned_is_clean(self, isolated_ipfs_dir):
        """The reported repro: pin/rm 500 + pin/ls 500 'is not pinned'."""
        posts = [
            _http_error_response({"Message": "pin/rm: not pinned", "Type": "error"}, status=500),
            _http_error_response({"Message": f"path '{self.CID}' is not pinned", "Type": "error"}, status=500),
        ]
        result = self._run_unpin(posts)
        assert result.exit_code != 0
        out = self._result_json(result)
        assert out["success"] is False
        assert "not pinned" in out["error"]
        assert "Kubo unpin failed" not in self._all_text(result)
        assert "500 Server Error" not in self._all_text(result)

    def test_pin_ls_500_other_message_stays_conservative(self, isolated_ipfs_dir):
        """A pin/ls 500 that is NOT the not-pinned answer keeps the warning."""
        posts = [
            _http_error_response({"Message": "internal error", "Type": "error"}, status=500),
            _http_error_response({"Message": "path 'x' is invalid", "Type": "error"}, status=500),
        ]
        result = self._run_unpin(posts)
        assert result.exit_code != 0
        assert "Kubo unpin failed" in self._all_text(result)

    def test_pin_ls_500_non_json_body_stays_conservative(self, isolated_ipfs_dir):
        """An unparseable pin/ls error body is an unknown state → warn."""
        r = MagicMock()
        r.status_code = 500
        r.text = "<html>bad gateway</html>"
        r.json.side_effect = ValueError("no json")
        err = requests.HTTPError("500 Server Error")
        err.response = r
        r.raise_for_status.side_effect = err
        posts = [
            _http_error_response({"Message": "not pinned", "Type": "error"}, status=500),
            r,
        ]
        result = self._run_unpin(posts)
        assert result.exit_code != 0
        assert "Kubo unpin failed" in self._all_text(result)
