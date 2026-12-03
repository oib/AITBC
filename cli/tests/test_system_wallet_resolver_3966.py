"""#3966 pins — the system-check wallet probe must use the daemon-key resolver.

`aitbc system check` printed `aitbc-wallet ok` (unauthenticated /health) yet
the `wallet` balance probe 401'd on node2: `_check_wallet_balance` read the
raw `config.wallet_api_key` instead of `_resolve_wallet_api_key`, so it
missed the daemon's own env file whose COORDINATOR_API_KEY outranks the
generic config (#3932 semantics). The probe now resolves like the dashboard.
"""

from __future__ import annotations

from unittest.mock import MagicMock

from aitbc_cli.commands import system as system_mod


def test_wallet_probe_uses_the_resolver(monkeypatch) -> None:
    config = MagicMock()
    config.wallet_daemon_url = "http://127.0.0.1:8108"
    captured = {}

    class FakeClient:
        def __init__(self, **kwargs):
            captured.update(kwargs)

        def get(self, path):
            raise system_mod.NetworkError("stop here — construction is what matters")

    monkeypatch.setattr(system_mod, "AITBCHTTPClient", FakeClient)
    monkeypatch.setattr(system_mod, "_resolve_wallet_api_key", lambda c: "resolved-daemon-key")
    system_mod._check_wallet_balance(config)
    assert captured["api_key"] == "resolved-daemon-key"


def test_wallet_probe_does_not_read_the_raw_config_attr(monkeypatch) -> None:
    config = MagicMock()
    config.wallet_daemon_url = "http://127.0.0.1:8108"
    config.wallet_api_key = "raw-config-key"
    captured = {}

    class FakeClient:
        def __init__(self, **kwargs):
            captured.update(kwargs)

        def get(self, path):
            raise system_mod.NetworkError("stop")

    monkeypatch.setattr(system_mod, "AITBCHTTPClient", FakeClient)
    monkeypatch.setattr(system_mod, "_resolve_wallet_api_key", lambda c: "resolved-daemon-key")
    system_mod._check_wallet_balance(config)
    assert captured["api_key"] != "raw-config-key"
