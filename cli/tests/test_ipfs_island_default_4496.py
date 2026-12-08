"""#4496: on island-topology nodes the CLI ipfs surface must default to the
island daemon (:5002), not the public kubo (:5001).

Both daemons answer on an island node; probing :5001 first meant every
`aitbc ipfs upload` landed in the public swarm where the island-dependent
flows (market host pre-pin, provider pin over bitswap) can never see it —
the paid hosting leg then died in a 120s pin/add hang. The probe order is
now island-first; nodes without an island daemon fall through to :5001
unchanged, and an explicit IPFS_API_URL keeps first priority.

Second pin: the buyer pre-lock pin passes a bounded timeout — pin/add has
no internal fetch deadline, so absent-swarm content hangs for the full
client timeout without one.
"""

import aitbc_cli.commands.ipfs as ipfs_mod


def _probe(monkeypatch, up_ports):
    """Stub daemon availability by port."""

    def fake_avail(ipfs_api: str = "") -> bool:
        return any(f":{port}" in ipfs_api for port in up_ports)

    monkeypatch.setattr(ipfs_mod, "_daemon_available", fake_avail)


def test_island_daemon_preferred_when_both_answer(monkeypatch):
    _probe(monkeypatch, {5001, 5002})
    monkeypatch.delenv("IPFS_API_URL", raising=False)
    monkeypatch.setattr(ipfs_mod, "IPFS_API", "http://127.0.0.1:5001")
    assert ipfs_mod.resolve_ipfs_api() == "http://127.0.0.1:5002"


def test_public_kubo_fallback_when_no_island_daemon(monkeypatch):
    _probe(monkeypatch, {5001})
    monkeypatch.delenv("IPFS_API_URL", raising=False)
    monkeypatch.setattr(ipfs_mod, "IPFS_API", "http://127.0.0.1:5001")
    assert ipfs_mod.resolve_ipfs_api() == "http://127.0.0.1:5001"


def test_explicit_env_override_keeps_first_priority(monkeypatch):
    """IPFS_API_URL=custom probes the custom daemon before the island one."""
    _probe(monkeypatch, {5002, 5001, 5999})
    monkeypatch.setenv("IPFS_API_URL", "http://127.0.0.1:5999")
    monkeypatch.setattr(ipfs_mod, "IPFS_API", "http://127.0.0.1:5999")
    assert ipfs_mod.resolve_ipfs_api() == "http://127.0.0.1:5999"


def test_none_when_no_daemon(monkeypatch):
    _probe(monkeypatch, set())
    monkeypatch.delenv("IPFS_API_URL", raising=False)
    monkeypatch.setattr(ipfs_mod, "IPFS_API", "http://127.0.0.1:5001")
    assert ipfs_mod.resolve_ipfs_api() is None


def test_pre_lock_pin_uses_bounded_timeout():
    """host._pin_hosting_cid must bound the pin/add wait — the buyer just
    uploaded locally, so a long bitswap hang means the wrong-daemon topology,
    not slow content."""
    import inspect

    import aitbc_cli.commands.market.host as host_mod

    assert host_mod._PRE_LOCK_PIN_TIMEOUT < ipfs_mod.TIMEOUT
    source = inspect.getsource(host_mod._pin_hosting_cid)
    assert "_PRE_LOCK_PIN_TIMEOUT" in source


def test_pin_cid_timeout_parameter():
    import inspect

    sig = inspect.signature(ipfs_mod._ipfs_pin_cid)
    assert "timeout" in sig.parameters
    assert sig.parameters["timeout"].default == ipfs_mod.TIMEOUT
