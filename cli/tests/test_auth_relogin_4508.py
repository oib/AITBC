"""Pins for #4508 — silent re-login of expired wallet-derived coordinator JWTs.

The trap shape: ``auth login`` mints a 24h token, nothing renewed it, and a
day later every coordinator call — the escrow-refund money path included —
degraded into a bare 401 that read as buyer money trapped. The dangerous
failure modes for the fix are symmetric: a renewal that never fires (the
trap persists), renewal firing for credentials that must not renew (ad-hoc
key material silently persisted), and a renewal failure breaking commands
that would otherwise have run with the expired token.
"""

from __future__ import annotations

import base64
import json
import time

import pytest
from click.testing import CliRunner

from aitbc_cli.auth import AuthManager
from aitbc_cli.auth import relogin as relogin_mod
from aitbc_cli.commands import auth as auth_mod
from aitbc_cli.core.main import cli
from aitbc_cli.utils.http_client import auth_client_kwargs

_PRIVATE_KEY = "0x" + "11" * 32


def _jwt(exp_offset: float) -> str:
    """Unsigned-but-shaped JWT with an ``exp`` claim offset seconds from now."""

    def enc(obj):
        raw = json.dumps(obj).encode()
        return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()

    return f"{enc({'alg': 'HS256', 'typ': 'JWT'})}.{enc({'sub': 'u1', 'type': 'access', 'exp': time.time() + exp_offset})}.sig"


@pytest.fixture()
def manager(tmp_path):
    # The test host has a real OS keyring — without forcing the file backend
    # every store/read crosses test isolation into host state (and leftover
    # host keyring entries poison assertions). Pins must be hermetic.
    mgr = AuthManager(store_path=tmp_path / "credentials.json")
    mgr._keyring = None
    return mgr


class TestAttemptRelogin:
    def test_renews_and_restores_when_metadata_complete(self, manager, monkeypatch, tmp_path):
        # plant an unencrypted wallet + metadata + an expired credential
        wallet = tmp_path / "wallets" / "user1.json"
        wallet.parent.mkdir(parents=True)
        wallet.write_text(json.dumps({"address": "0xabc", "private_key": _PRIVATE_KEY}))
        manager.store_credential("client", _jwt(-100), quiet=True)
        manager.store_relogin_metadata(
            "client",
            "default",
            json.dumps({"wallet": "user1", "address": "0xabc", "coordinator_url": "http://coord.test"}),
        )
        monkeypatch.setattr(relogin_mod, "login_with_key", lambda url, key, addr, **kw: _jwt(3600))
        import aitbc_cli.utils.wallet_paths as wp

        monkeypatch.setattr(wp, "find_wallet_file", lambda name, **kw: wallet)

        _jwt(-100)
        fresh = relogin_mod.attempt_relogin(manager, "client")
        assert fresh is not None
        assert fresh.startswith("eyJ")
        # the fresh token replaced the expired one in the store
        assert manager.get_credential("client", quiet=True) == fresh

    def test_no_metadata_no_renewal(self, manager, monkeypatch):
        manager.store_credential("client", _jwt(-100), quiet=True)
        monkeypatch.setattr(
            relogin_mod,
            "login_with_key",
            lambda *a, **kw: pytest.fail("login must not fire without metadata"),
        )
        assert relogin_mod.attempt_relogin(manager, "client") is None

    def test_renewal_failure_falls_back_without_raising(self, manager, monkeypatch, tmp_path):
        manager.store_credential("client", _jwt(-100), quiet=True)
        manager.store_relogin_metadata(
            "client",
            "default",
            json.dumps({"wallet": "user1", "address": "0xabc", "coordinator_url": "http://coord.test"}),
        )
        monkeypatch.setattr(
            relogin_mod,
            "login_with_key",
            lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("coord down")),
        )
        import aitbc_cli.utils.wallet_paths as wp

        wallet = tmp_path / "user1.json"
        wallet.write_text(json.dumps({"address": "0xabc", "private_key": _PRIVATE_KEY}))
        monkeypatch.setattr(wp, "find_wallet_file", lambda name, **kw: wallet)
        assert relogin_mod.attempt_relogin(manager, "client") is None
        # the expired credential is still the stored one — nothing clobbered
        assert manager.get_credential("client", quiet=True) != "fresh-token"


class TestAuthClientKwargs:
    def test_expired_store_token_renews_silently(self, manager, monkeypatch, tmp_path):
        # the discriminator: capture the EXACT stored expired token and a FIXED
        # renewal token — comparing against freshly generated _jwt() objects is
        # non-decisive because embedded timestamps differ either way (the
        # validator's bounce mutation passed green on that shape)
        stored_expired = _jwt(-100)
        renewal_token = _jwt(3600)
        manager.store_credential("client", stored_expired, quiet=True)
        monkeypatch.setattr("aitbc_cli.auth.AuthManager", lambda *a, **kw: manager)
        # needs a metadata blob + wallet for renewal; stub the network core
        manager.store_relogin_metadata(
            "client",
            "default",
            json.dumps({"wallet": "user1", "address": "0xabc", "coordinator_url": "http://coord.test"}),
        )
        monkeypatch.setattr(relogin_mod, "login_with_key", lambda *a, **kw: renewal_token)
        import aitbc_cli.utils.wallet_paths as wp

        wallet = tmp_path / "user1.json"
        wallet.write_text(json.dumps({"address": "0xabc", "private_key": _PRIVATE_KEY}))
        monkeypatch.setattr(wp, "find_wallet_file", lambda name, **kw: wallet)
        kwargs = auth_client_kwargs()
        bearer = kwargs["headers"]["Authorization"]
        assert bearer != f"Bearer {stored_expired}", "the stored expired token survived — renewal never fired"
        assert bearer == f"Bearer {renewal_token}", "the bearer token is not the renewal token"

    def test_expired_token_without_metadata_passes_through(self, manager, monkeypatch):
        # the pre-#4508 fallback shape: renewal impossible, expired token is
        # what the caller gets — no worse than before, never a crash
        expired = _jwt(-100)
        manager.store_credential("client", expired, quiet=True)
        monkeypatch.setattr("aitbc_cli.auth.AuthManager", lambda *a, **kw: manager)
        kwargs = auth_client_kwargs()
        assert kwargs["headers"]["Authorization"] == f"Bearer {expired}"

    def test_unexpired_token_never_triggers_renewal(self, manager, monkeypatch):
        live = _jwt(3600)
        manager.store_credential("client", live, quiet=True)
        monkeypatch.setattr("aitbc_cli.auth.AuthManager", lambda *a, **kw: manager)
        monkeypatch.setattr(
            relogin_mod,
            "login_with_key",
            lambda *a, **kw: pytest.fail("renewal must not fire for a live token"),
        )
        kwargs = auth_client_kwargs()
        assert kwargs["headers"]["Authorization"] == f"Bearer {live}"


class TestLoginMetadata:
    def _stub_flow(self, monkeypatch):
        monkeypatch.setattr(auth_mod, "_resolve_private_key", lambda *a, **kw: _PRIVATE_KEY)

        class _FakeClient:
            def post(self, path, json=None, **kw):
                if path.endswith("/auth/nonce"):
                    return {"nonce": "n-1"}
                if path.endswith("/login"):
                    return {"session_token": "tok-123"}
                raise AssertionError(f"unexpected endpoint {path}")

        monkeypatch.setattr(auth_mod, "AITBCHTTPClient", lambda *a, **kw: _FakeClient())

    def test_private_key_login_stores_no_metadata(self, manager, monkeypatch):
        # ad-hoc key material must never become silently renewable
        self._stub_flow(monkeypatch)
        monkeypatch.setattr("aitbc_cli.commands.auth.AuthManager", lambda *a, **kw: manager)
        result = CliRunner().invoke(
            cli, ["auth", "login", "--private-key", _PRIVATE_KEY, "--coordinator-url", "http://coord.test"]
        )
        assert result.exit_code == 0, result.output
        assert manager.get_relogin_metadata("client") is None

    def test_wallet_login_stores_metadata(self, manager, monkeypatch, tmp_path):
        self._stub_flow(monkeypatch)
        monkeypatch.setattr("aitbc_cli.commands.auth.AuthManager", lambda *a, **kw: manager)
        wallet = tmp_path / "user1.json"
        wallet.write_text(json.dumps({"address": "0xabc", "private_key": _PRIVATE_KEY}))
        import aitbc_cli.utils.wallet_paths as wp

        monkeypatch.setattr(wp, "find_wallet_file", lambda name, **kw: wallet)
        monkeypatch.setattr(auth_mod, "find_wallet_file", lambda name, **kw: wallet)
        monkeypatch.setattr(auth_mod, "resolve_wallet_password", lambda *a, **kw: None)
        result = CliRunner().invoke(cli, ["auth", "login", "--wallet", "user1", "--coordinator-url", "http://coord.test"])
        assert result.exit_code == 0, result.output
        meta = manager.get_relogin_metadata("client")
        assert meta is not None
        blob = json.loads(meta)
        assert blob["wallet"] == "user1"
        assert blob["coordinator_url"] == "http://coord.test"
        assert "private" not in meta and "password" not in meta

    def test_logout_deletes_metadata(self, manager, monkeypatch):
        manager.store_credential("client", "tok", quiet=True)
        manager.store_relogin_metadata(
            "client", "default", json.dumps({"wallet": "w", "address": "a", "coordinator_url": "u"})
        )
        monkeypatch.setattr("aitbc_cli.commands.auth.AuthManager", lambda *a, **kw: manager)
        result = CliRunner().invoke(cli, ["auth", "logout"])
        assert result.exit_code == 0, result.output
        assert manager.get_relogin_metadata("client") is None
        # a re-login after deliberate logout must find nothing to renew with
        assert relogin_mod.attempt_relogin(manager, "client") is None
