"""CLI-TRADE-MATCH-ALL-ARRAY-1 (#4620): `aitbc trade match-all` must render
the bare JSON array returned by POST /v1/trading/inter-chain/match-all.

The endpoint answers ``list[dict]`` of match results, but the command used
``AITBCHTTPClient.post()``, which narrows the body through ``expect_object``
and raises TypeError on arrays — every invocation aborted with exit 5
("Error matching trades"). Same defect class as #529 (GET arrays) and
#490 (`market jobs`): the command must use ``post_json()`` and handle both
array and object shapes.
"""

import json

import pytest
from click.testing import CliRunner

import aitbc_cli.commands.trade as trade_mod
from aitbc.exceptions import NetworkError
from aitbc_cli.commands.trade import trade

_MATCHES = [
    {"trade_id": "t-1", "matched_trade_id": "t-2", "status": "matched"},
    {"trade_id": "t-3", "matched_trade_id": "t-4", "status": "matched"},
]
_OBJECT = {"matched": 2, "results": _MATCHES}


class _ArrayThenObjectClient:
    """Mimics AITBCHTTPClient: post() narrows to object via expect_object.

    Alternates between an array and an object payload so the command is
    exercised against both shapes.
    """

    def __init__(self):
        self._payloads = [_MATCHES, _OBJECT]
        self.calls = 0

    def post(self, path, data=None, json=None, headers=None):
        raise TypeError(f"Expected JSON object from http://trading{path}, got list")

    def post_json(self, path, data=None, json=None, headers=None):
        payload = self._payloads[self.calls % len(self._payloads)]
        self.calls += 1
        return payload

    def close(self):
        pass


class _FailingClient:
    def post_json(self, path, data=None, json=None, headers=None):
        raise NetworkError("connection refused")

    def close(self):
        pass


@pytest.fixture
def runner():
    return CliRunner()


def _patch_client(monkeypatch, client):
    monkeypatch.setattr(trade_mod, "_get_client", lambda *a, **kw: client)


def test_match_all_array_shape_json(runner, monkeypatch):
    _patch_client(monkeypatch, _ArrayThenObjectClient())
    result = runner.invoke(trade, ["match-all", "--format", "json"], obj={"output_format": "json"})
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert isinstance(payload, list)
    assert [row["trade_id"] for row in payload] == ["t-1", "t-3"]


def test_match_all_array_shape_table(runner, monkeypatch):
    _patch_client(monkeypatch, _ArrayThenObjectClient())
    result = runner.invoke(trade, ["match-all"], obj={})
    assert result.exit_code == 0, result.output
    assert "t-1" in result.output
    assert "t-3" in result.output


def test_match_all_object_shape_still_renders(runner, monkeypatch):
    client = _ArrayThenObjectClient()
    client.calls = 1  # force the object payload
    _patch_client(monkeypatch, client)
    result = runner.invoke(trade, ["match-all", "--format", "json"], obj={"output_format": "json"})
    assert result.exit_code == 0, result.output
    assert "matched" in result.output


def test_match_all_empty_array_table_prints_zero_matches(runner, monkeypatch):
    class _EmptyClient:
        def post_json(self, path, data=None, json=None, headers=None):
            return []

        def close(self):
            pass

    _patch_client(monkeypatch, _EmptyClient())
    result = runner.invoke(trade, ["match-all"], obj={})
    assert result.exit_code == 0, result.output
    assert "No pending trades matched" in result.output


def test_match_all_empty_array_json_stays_machine_readable(runner, monkeypatch):
    class _EmptyClient:
        def post_json(self, path, data=None, json=None, headers=None):
            return []

        def close(self):
            pass

    _patch_client(monkeypatch, _EmptyClient())
    result = runner.invoke(trade, ["match-all", "--format", "json"], obj={"output_format": "json"})
    assert result.exit_code == 0, result.output
    assert json.loads(result.output) == []


def test_match_all_network_error_still_aborts(runner, monkeypatch):
    _patch_client(monkeypatch, _FailingClient())
    result = runner.invoke(trade, ["match-all"], obj={})
    assert result.exit_code != 0
    assert "Error" in result.output or "error" in result.output
