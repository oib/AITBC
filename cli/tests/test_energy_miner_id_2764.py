"""#2764 — `energy provider register` / `suggest --register` must send
``X-Miner-ID`` on the native rail so unbound miner keys resolve to the
profile-owning miner instead of the derived ``miner_<hash>`` (which 403s on
GPURegistry ownership).
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from click.testing import CliRunner

from aitbc_cli.commands import energy as energy_mod
from aitbc_cli.commands.energy import _native_energy_request, _resolve_miner_id, energy
from aitbc_cli.utils.http_client import NetworkError


class _FakeClient:
    """Captures constructor kwargs; answers every call with {}."""

    instances: list[_FakeClient] = []

    def __init__(self, base_url=None, timeout=None, **kwargs):
        self.base_url = base_url
        self.timeout = timeout
        self.kwargs = kwargs
        self.headers = dict(kwargs.get("headers") or {})
        if kwargs.get("api_key"):
            self.headers["X-API-Key"] = kwargs["api_key"]
        _FakeClient.instances.append(self)

    def post(self, path, json=None, **_kw):
        self.last_post = (path, json)
        return {"status": "registered"}

    def get(self, path, params=None, **_kw):
        self.last_get = (path, params)
        return {}


@pytest.fixture(autouse=True)
def _fake_transport(monkeypatch):
    _FakeClient.instances = []
    monkeypatch.setattr(energy_mod, "AITBCHTTPClient", _FakeClient)
    monkeypatch.setattr(energy_mod, "auth_client_kwargs", lambda *a, **k: {"api_key": "miner-key"})
    # Deterministic "no miner env files" — node2 really has /etc/aitbc/aitbc-miner.env.
    monkeypatch.setattr("aitbc_cli.commands.dashboard._miner_env", lambda: {})


def _native_config():
    return SimpleNamespace(
        evm_rpc_url=None,
        energy_pricing_contract_address=None,
        coordinator_api_url="http://localhost:8203",
        native_coordinator_url="http://coord.test",
        api_key=None,
    )


@pytest.fixture
def runner():
    return CliRunner()


@pytest.fixture
def native_cfg(monkeypatch):
    cfg = _native_config()
    monkeypatch.setattr(energy_mod, "get_config", lambda: cfg)
    monkeypatch.setattr("aitbc_cli.config.get_config", lambda: cfg)
    return cfg


REGISTER_ARGS = [
    "provider",
    "register",
    "--resource-id",
    "res-1",
    "--provider-address",
    "0x" + "22" * 20,
    "--model-id",
    "test-gpu",
    "--tbp-watts",
    "300",
    "--eur-per-kwh",
    "0.30",
]


class TestMinerIdResolution:
    def test_explicit_beats_env(self, monkeypatch):
        monkeypatch.setenv("MINER_ID", "env-miner")
        assert _resolve_miner_id("flag-miner") == "flag-miner"

    def test_env_fallback(self, monkeypatch):
        monkeypatch.setenv("MINER_ID", "env-miner")
        assert _resolve_miner_id(None) == "env-miner"

    def test_unresolved_is_empty(self, monkeypatch):
        monkeypatch.delenv("MINER_ID", raising=False)
        assert _resolve_miner_id(None) == ""


class TestNativeEnergyRequestHeader:
    def test_miner_id_sets_header_alongside_api_key(self, monkeypatch):
        monkeypatch.setattr(
            energy_mod,
            "auth_client_kwargs",
            lambda *a, **k: {"headers": {"Authorization": "Bearer jwt"}, "api_key": "k"},
        )
        monkeypatch.setattr(energy_mod, "get_config", lambda: _native_config())
        _native_energy_request(None, "post", "/v1/market/native-energy/profile", miner=True, miner_id="miner-1", json_body={})
        client = _FakeClient.instances[0]
        assert client.headers["X-Miner-ID"] == "miner-1"
        assert client.headers["Authorization"] == "Bearer jwt"
        assert client.headers["X-API-Key"] == "k"

    def test_no_miner_id_sends_no_header(self, monkeypatch):
        monkeypatch.setattr(energy_mod, "get_config", lambda: _native_config())
        _native_energy_request(None, "post", "/v1/market/native-energy/profile", miner=True, json_body={})
        assert "X-Miner-ID" not in _FakeClient.instances[0].headers


class TestProviderRegister:
    def test_miner_id_flag_reaches_header(self, runner, native_cfg):
        result = runner.invoke(energy, REGISTER_ARGS + ["--miner-id", "miner-1"], obj={})
        assert result.exit_code == 0, result.output
        assert _FakeClient.instances[0].headers["X-Miner-ID"] == "miner-1"
        assert _FakeClient.instances[0].last_post[0] == "/v1/market/native-energy/profile"

    def test_miner_id_env_fallback_reaches_header(self, runner, native_cfg, monkeypatch):
        monkeypatch.setenv("MINER_ID", "env-miner")
        result = runner.invoke(energy, REGISTER_ARGS, obj={})
        assert result.exit_code == 0, result.output
        assert _FakeClient.instances[0].headers["X-Miner-ID"] == "env-miner"

    def test_no_miner_id_warns_and_omits_header(self, runner, native_cfg, monkeypatch):
        monkeypatch.delenv("MINER_ID", raising=False)
        result = runner.invoke(energy, REGISTER_ARGS, obj={})
        assert result.exit_code == 0, result.output
        assert "miner_<hash>" in result.output
        assert "X-Miner-ID" not in _FakeClient.instances[0].headers


class TestAuthRejectionHint:
    """#4735: a 401 on a native-energy write must name the credential class
    the rail accepts — the bare 'Invalid API key' sent the S56 replay hunting
    through wallet logins that can never satisfy miner auth."""

    @staticmethod
    def _rejecting_post(self, path, json=None, **_kw):
        raise NetworkError(
            "POST request failed: 401 Client Error: Unauthorized for url: "
            "http://127.0.0.1/c/v1/market/native-energy/profile: Invalid API key"
        )

    def test_miner_write_401_names_the_miner_service_key(self, monkeypatch, native_cfg):
        monkeypatch.setattr(_FakeClient, "post", self._rejecting_post)
        with pytest.raises(NetworkError) as ei:
            _native_energy_request(None, "post", "/v1/market/native-energy/profile", miner=True, json_body={})
        assert "miner service credential" in str(ei.value)

    def test_admin_write_401_names_the_admin_credential(self, monkeypatch, native_cfg):
        monkeypatch.setattr(_FakeClient, "post", self._rejecting_post)
        with pytest.raises(NetworkError) as ei:
            _native_energy_request(None, "post", "/v1/market/native-energy/rate", credential="admin", json_body={})
        assert "admin service credential" in str(ei.value)

    def test_non_auth_failure_gets_no_hint(self, monkeypatch, native_cfg):
        def _boom(self, path, json=None, **_kw):
            raise NetworkError("connection refused")

        monkeypatch.setattr(_FakeClient, "post", _boom)
        with pytest.raises(NetworkError) as ei:
            _native_energy_request(None, "post", "/v1/market/native-energy/profile", miner=True, json_body={})
        assert "auth rejected" not in str(ei.value)


class TestClientCredentialFallback:
    """#4735: with no miner/admin credential resolvable, native-energy calls
    fall back to the client credential — GET /rate sits at AuthLevel.ANY, so
    a wallet-login JWT satisfies it; before the fallback the CLI sent nothing
    and ate a bare 401 on a host without /etc/aitbc/aitbc-miner.env."""

    def test_miner_request_falls_back_to_client_jwt(self, monkeypatch, native_cfg):
        def _kwargs(explicit, config_key, *, credential="client", **_kw):
            if credential == "miner":
                return {}
            return {"headers": {"Authorization": "Bearer client-jwt"}}

        monkeypatch.setattr(energy_mod, "auth_client_kwargs", _kwargs)
        _native_energy_request(None, "get", "/v1/market/native-energy/rate", miner=True)
        assert _FakeClient.instances[0].headers["Authorization"] == "Bearer client-jwt"

    def test_resolvable_miner_key_skips_fallback(self, monkeypatch, native_cfg):
        calls = []

        def _kwargs(explicit, config_key, *, credential="client", **_kw):
            calls.append(credential)
            return {"api_key": "miner-key"}

        monkeypatch.setattr(energy_mod, "auth_client_kwargs", _kwargs)
        _native_energy_request(None, "get", "/v1/market/native-energy/rate", miner=True)
        assert calls == ["miner"]
        assert _FakeClient.instances[0].headers["X-API-Key"] == "miner-key"


class TestMinerBindingMismatchSurfaced:
    """#4914: a valid miner key + mismatched X-Miner-ID got 'Invalid API key' —
    a later fallback base's generic 401 masked the coordinator's 403 that
    named the binding mismatch. The surfaced error must name the mismatch
    and say how to fix it."""

    @staticmethod
    def _binding_then_generic(self, path, json=None, **_kw):
        if "coord.test" in (self.base_url or ""):
            raise NetworkError(
                "POST request failed: 403 Client Error: Forbidden for url: "
                "http://coord.test/v1/market/native-energy/profile: "
                "X-Miner-ID does not match the miner this API key is bound to"
            )
        raise NetworkError(
            "POST request failed: 401 Client Error: Unauthorized for url: "
            "http://127.0.0.1/c/v1/market/native-energy/profile: Invalid API key"
        )

    def test_binding_mismatch_beats_later_generic_401(self, monkeypatch, native_cfg):
        monkeypatch.setattr(_FakeClient, "post", self._binding_then_generic)
        with pytest.raises(NetworkError) as ei:
            _native_energy_request(None, "post", "/v1/market/native-energy/profile", miner=True, json_body={})
        msg = str(ei.value)
        assert "does not match the miner" in msg
        assert "Invalid API key" not in msg
        assert "--miner-id" in msg or "MINER_ID" in msg

    def test_unbound_key_detail_names_the_binding_fix(self, monkeypatch, native_cfg):
        def _unbound(self, path, json=None, **_kw):
            raise NetworkError(
                "POST request failed: 403 Client Error: Forbidden for url: "
                "http://coord.test/v1/market/native-energy/profile: "
                "API key is not bound to a miner id — set MINER_API_KEY_BINDINGS or omit X-Miner-ID"
            )

        monkeypatch.setattr(_FakeClient, "post", _unbound)
        with pytest.raises(NetworkError) as ei:
            _native_energy_request(None, "post", "/v1/market/native-energy/profile", miner=True, json_body={})
        assert "MINER_API_KEY_BINDINGS" in str(ei.value)

    def test_auth_rejection_survives_later_connection_failure(self, monkeypatch, native_cfg):
        def _flaky(self, path, json=None, **_kw):
            if "coord.test" in (self.base_url or ""):
                raise NetworkError(
                    "POST request failed: 403 Client Error: Forbidden for url: "
                    "http://coord.test/v1/market/native-energy/profile: "
                    "X-Miner-ID does not match the miner this API key is bound to"
                )
            raise NetworkError("connection refused")

        monkeypatch.setattr(_FakeClient, "post", _flaky)
        with pytest.raises(NetworkError) as ei:
            _native_energy_request(None, "post", "/v1/market/native-energy/profile", miner=True, json_body={})
        assert "does not match the miner" in str(ei.value)
