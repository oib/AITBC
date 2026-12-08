"""#4495: `aitbc ipfs island swarm-key` must not be shadowed by a drifted
generic config api_key.

Current provisioning writes the *market* service key into the CLI config
`api_key` slot. The coordinator middleware rejects it (it validates miner
keys), and because the swarm-key flow consulted the config key first it
never reached the node-local coordinator credential resolution — every
swarm-key attempt died at the nonce step with 401, even though a valid
miner key sat in /etc/aitbc/aitbc-coordinator-api.env on the same host.

Post-fix contract: candidates are ordered explicit-flag > env/env-file
resolution > generic config key, and a 401 on one candidate falls through
to the next instead of aborting the flow.
"""

import aitbc_cli.commands.ipfs as ipfs_mod


class _Resp:
    def __init__(self, status, payload=None):
        self.status_code = status
        self._payload = payload or {}
        self.text = str(self._payload)

    def json(self):
        return self._payload

    def raise_for_status(self):
        if self.status_code >= 400:
            import requests

            err = requests.HTTPError(f"{self.status_code} error")
            err.response = self
            raise err


def test_candidates_order_env_file_before_config(monkeypatch):
    """The env/env-file resolution (miner keys) outranks the generic config
    key, which current provisioning fills with the market service key."""
    monkeypatch.setattr(ipfs_mod, "_resolve_api_key", lambda data: "miner-key")
    monkeypatch.setattr(ipfs_mod, "get_config", lambda: type("C", (), {"api_key": "market-key"})())
    assert ipfs_mod._resolve_swarm_api_key_candidates(None) == ["miner-key", "market-key"]


def test_candidates_explicit_flag_first(monkeypatch):
    monkeypatch.setattr(ipfs_mod, "_resolve_api_key", lambda data: "miner-key")
    monkeypatch.setattr(ipfs_mod, "get_config", lambda: type("C", (), {"api_key": "market-key"})())
    assert ipfs_mod._resolve_swarm_api_key_candidates("flag-key") == ["flag-key", "miner-key", "market-key"]


def test_candidates_dedup(monkeypatch):
    monkeypatch.setattr(ipfs_mod, "_resolve_api_key", lambda data: "same-key")
    monkeypatch.setattr(ipfs_mod, "get_config", lambda: type("C", (), {"api_key": "same-key"})())
    assert ipfs_mod._resolve_swarm_api_key_candidates(None) == ["same-key"]


def test_nonce_falls_through_on_401(monkeypatch):
    """A 401 on the first (drifted) credential must not abort the flow —
    the next candidate is tried and its key returned for the signed POST."""
    calls = []

    def fake_post(url, json=None, headers=None, timeout=None):
        key = headers.get("X-Api-Key")
        calls.append(key)
        if key == "market-key":
            return _Resp(401, {"detail": "Invalid API key"})
        return _Resp(200, {"nonce": "abc123"})

    monkeypatch.setattr(ipfs_mod.requests, "post", fake_post)
    nonce, working = ipfs_mod._request_swarm_nonce(None, "http://coord", ["market-key", "miner-key"], "c", "i", "0xm")
    assert calls == ["market-key", "miner-key"]
    assert nonce == "abc123"
    assert working == "miner-key"


def test_nonce_last_key_401_aborts(monkeypatch):
    """When even the last candidate 401s the flow aborts as before."""

    def fake_post(url, json=None, headers=None, timeout=None):
        return _Resp(401, {"detail": "Invalid API key"})

    monkeypatch.setattr(ipfs_mod.requests, "post", fake_post)
    aborted = {}

    def fake_abort(ctx, msg, from_exception=None):
        aborted["msg"] = msg
        raise SystemExit(1)

    monkeypatch.setattr(ipfs_mod, "abort", fake_abort)
    try:
        ipfs_mod._request_swarm_nonce(None, "http://coord", ["bad-key"], "c", "i", "0xm")
    except SystemExit:
        pass
    assert "Failed to request swarm key" in aborted.get("msg", "")
