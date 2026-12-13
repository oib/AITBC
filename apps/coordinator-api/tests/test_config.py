"""Tests for coordinator-api configuration."""

import pytest


def test_settings_singleton():
    """Test that settings can be loaded."""
    from coordinator_api.config import settings

    assert settings.app_name == "AITBC Coordinator API"
    assert settings.port == 8203


def test_database_config():
    """Test database configuration defaults."""
    from coordinator_api.config import DatabaseConfig

    db = DatabaseConfig()
    assert db.adapter in ("sqlite", "postgresql")
    assert db.pool_size == 10
    assert db.max_overflow == 20


def test_cors_validation():
    """Test CORS origins include localhost in development."""
    from coordinator_api.config import Settings

    settings = Settings()
    origins = settings.allow_origins
    assert "http://localhost:8203" in origins


def test_rate_limits():
    """Test rate limit configuration values."""
    from coordinator_api.config import settings

    assert settings.rate_limit_jobs_submit == "100/minute"
    assert settings.rate_limit_miner_register == "30/minute"
    assert settings.rate_limit_exchange_payment == "20/minute"


class TestApiKeyLists:
    """V23-68b: the documented way to set these keys used to stop Settings from constructing.

    `parse_api_keys` handles a comma-separated string, but pydantic-settings JSON-decodes a
    complex-typed environment variable before any validator sees it and raises SettingsError
    when that fails. So `MINER_API_KEYS=a,b` — what docs/ops/follower-api-key.md asks
    operators for — raised at import, which is where coordinator-api reads its settings.
    """

    def test_comma_separated_env_is_accepted(self, monkeypatch):
        from coordinator_api.config import Settings

        monkeypatch.setenv("MINER_API_KEYS", "miner-key-1234567890,miner-key-0987654321")

        assert Settings().miner_api_keys == ["miner-key-1234567890", "miner-key-0987654321"]

    def test_json_env_is_still_accepted(self, monkeypatch):
        from coordinator_api.config import Settings

        monkeypatch.setenv("ADMIN_API_KEYS", '["admin-key-1234567890"]')

        assert Settings().admin_api_keys == ["admin-key-1234567890"]

    def test_unset_stays_empty(self, monkeypatch):
        from coordinator_api.config import Settings

        monkeypatch.delenv("CLIENT_API_KEYS", raising=False)

        assert Settings().client_api_keys == []


class TestKeysAreNotHubCredentials:
    """V23-68c: the deployed miner authenticated with the published hub key.

    `MINER_API_KEY` in /etc/aitbc/aitbc-miner.env and `COORDINATOR_API_KEY` in the
    coordinator's environment held one value, and `COORDINATOR_API_KEY` is published in a
    world-readable bootstrap file. V23-68 removed the *code path* that promoted the hub key to
    a miner credential; it could still arrive by configuration, and did.
    """

    HUB_KEY = "hub-key-published-1234567890"

    def test_a_miner_key_may_not_be_the_coordinator_key(self, monkeypatch):
        from pydantic import ValidationError

        from coordinator_api.config import Settings

        monkeypatch.setenv("COORDINATOR_API_KEY", self.HUB_KEY)
        monkeypatch.setenv("MINER_API_KEYS", f'["{self.HUB_KEY}"]')

        with pytest.raises(ValidationError, match="reuses COORDINATOR_API_KEY"):
            Settings()

    def test_a_miner_key_may_not_be_the_secret_key(self, monkeypatch):
        from pydantic import ValidationError

        from coordinator_api.config import Settings

        monkeypatch.delenv("COORDINATOR_API_KEY", raising=False)
        monkeypatch.setenv("SECRET_KEY", self.HUB_KEY)
        monkeypatch.setenv("MINER_API_KEYS", f'["{self.HUB_KEY}"]')

        with pytest.raises(ValidationError, match="reuses COORDINATOR_API_KEY or SECRET_KEY"):
            Settings()

    def test_the_admin_and_client_lists_are_checked_too(self, monkeypatch):
        from pydantic import ValidationError

        from coordinator_api.config import Settings

        monkeypatch.setenv("COORDINATOR_API_KEY", self.HUB_KEY)
        monkeypatch.setenv("ADMIN_API_KEYS", f'["{self.HUB_KEY}"]')

        with pytest.raises(ValidationError, match="ADMIN_API_KEYS"):
            Settings()

    def test_a_distinct_miner_key_is_fine(self, monkeypatch):
        """The check must not reject the correct configuration — the deployed one."""
        from coordinator_api.config import Settings

        monkeypatch.setenv("COORDINATOR_API_KEY", self.HUB_KEY)
        monkeypatch.setenv("MINER_API_KEYS", '["miner-own-key-1234567890"]')

        assert Settings().miner_api_keys == ["miner-own-key-1234567890"]

    def test_startup_says_so_when_the_list_is_empty(self, monkeypatch, caplog):
        """V23-68c: `validate_api_keys` only rejects an empty list in production.

        Outside production an unset `MINER_API_KEYS` is accepted and then refuses
        every miner. Startup logs it instead of passing silently.
        """
        import logging

        from coordinator_api import config

        monkeypatch.setattr(config.settings, "miner_api_keys", [])

        with caplog.at_level(logging.WARNING):
            config.validate_critical_environment_variables()

        assert "MINER_API_KEYS is empty" in caplog.text

    def test_startup_is_quiet_when_keys_are_configured(self, monkeypatch, caplog):
        import logging

        from coordinator_api import config

        monkeypatch.setattr(config.settings, "miner_api_keys", ["miner-own-key-1234567890"])

        with caplog.at_level(logging.WARNING):
            config.validate_critical_environment_variables()

        assert "MINER_API_KEYS is empty" not in caplog.text

    def test_the_check_runs_outside_production(self, monkeypatch):
        """Outside production the empty-list guard stays off."""
        from pydantic import ValidationError

        from coordinator_api.config import Settings

        monkeypatch.setenv("ENVIRONMENT", "development")
        monkeypatch.setenv("COORDINATOR_API_KEY", self.HUB_KEY)
        monkeypatch.setenv("MINER_API_KEYS", f'["{self.HUB_KEY}"]')

        with pytest.raises(ValidationError):
            Settings()


class TestLocalhostRpcGuard:
    """Production rejects a localhost BLOCKCHAIN_RPC_URL unless explicitly opted in.

    The fleet runs production declared through NODE_ENV only, and every node
    deliberately uses its own local replica — so the guard must see NODE_ENV and
    must honor the ALLOW_LOCAL_BLOCKCHAIN_RPC escape hatch.
    """

    PROD_KWARGS = {
        "allow_origins": ["https://example.com"],
        "secret_key": "s" * 32,
        "jwt_secret": "j" * 32,
        "client_api_keys": ["client-key-1234567890"],
        "miner_api_keys": ["miner-key-1234567890"],
        "admin_api_keys": ["admin-key-1234567890"],
    }

    @pytest.fixture(autouse=True)
    def _clean_env(self, monkeypatch):
        for var in ("ENVIRONMENT", "APP_ENV", "NODE_ENV", "ALLOW_LOCAL_BLOCKCHAIN_RPC", "DEBUG"):
            monkeypatch.delenv(var, raising=False)

    @pytest.mark.parametrize("var", ["ENVIRONMENT", "APP_ENV", "NODE_ENV"])
    def test_localhost_rejected_in_production(self, monkeypatch, var):
        from pydantic import ValidationError

        from coordinator_api.config import Settings

        monkeypatch.setenv(var, "production")
        with pytest.raises(ValidationError, match="localhost in production"):
            Settings(blockchain_rpc_url="http://127.0.0.1:8202", **self.PROD_KWARGS)

    @pytest.mark.parametrize("var", ["ENVIRONMENT", "APP_ENV", "NODE_ENV"])
    def test_localhost_allowed_with_opt_in(self, monkeypatch, var):
        from coordinator_api.config import Settings

        monkeypatch.setenv(var, "production")
        monkeypatch.setenv("ALLOW_LOCAL_BLOCKCHAIN_RPC", "1")
        settings = Settings(blockchain_rpc_url="http://127.0.0.1:8202", **self.PROD_KWARGS)
        assert settings.blockchain_rpc_url == "http://127.0.0.1:8202"

    def test_environment_development_beats_node_env_production(self, monkeypatch):
        """Precedence: an explicit non-production ENVIRONMENT wins over NODE_ENV."""
        from coordinator_api.config import Settings

        monkeypatch.setenv("NODE_ENV", "production")
        monkeypatch.setenv("ENVIRONMENT", "development")
        settings = Settings(blockchain_rpc_url="http://localhost:8202")
        assert settings.blockchain_rpc_url == "http://localhost:8202"

    def test_remote_url_needs_no_opt_in(self, monkeypatch):
        from coordinator_api.config import Settings

        monkeypatch.setenv("NODE_ENV", "production")
        settings = Settings(blockchain_rpc_url="https://rpc.example.com", **self.PROD_KWARGS)
        assert settings.blockchain_rpc_url == "https://rpc.example.com"


def test_fhe_enabled_defaults_by_arch(monkeypatch):
    """fhe_enabled follows tenseal platform support unless explicitly set."""
    from coordinator_api import config as config_mod
    from coordinator_api.config import Settings

    monkeypatch.delenv("FHE_ENABLED", raising=False)
    monkeypatch.setattr(config_mod.platform, "machine", lambda: "aarch64")
    assert Settings().fhe_enabled is False

    monkeypatch.setattr(config_mod.platform, "machine", lambda: "x86_64")
    assert Settings().fhe_enabled is True

    monkeypatch.setenv("FHE_ENABLED", "true")
    monkeypatch.setattr(config_mod.platform, "machine", lambda: "aarch64")
    assert Settings().fhe_enabled is True


class TestReceiptSigningStatusLog:
    """_log_receipt_signing_status must page (ERROR) at every boot without
    RECEIPT_SIGNING_KEY_HEX — production AND non-production (#4612): a
    sandbox/dev coordinator without the key looks healthy while every paid
    job wedges at acceptance, so the journal-errors monitor must see it
    regardless of environment."""

    def _settings(self, *, key, env):
        from types import SimpleNamespace

        return SimpleNamespace(receipt_signing_key_hex=key, environment=env)

    def test_production_without_key_logs_error(self, monkeypatch, caplog):
        import logging

        from coordinator_api import main

        monkeypatch.setattr(main, "settings", self._settings(key=None, env="production"))
        with caplog.at_level(logging.ERROR, logger="coordinator_api.main"):
            main._log_receipt_signing_status()
        assert any("RECEIPT_SIGNING_KEY_HEX" in r.message for r in caplog.records)

    def test_production_with_key_logs_info_not_error(self, monkeypatch, caplog):
        import logging

        from coordinator_api import main

        monkeypatch.setattr(main, "settings", self._settings(key="ab" * 32, env="production"))
        with caplog.at_level(logging.INFO, logger="coordinator_api.main"):
            main._log_receipt_signing_status()
        assert not any(r.levelno >= logging.ERROR for r in caplog.records)
        assert any("Receipt signing: enabled" in r.message for r in caplog.records)

    def test_development_without_key_logs_error(self, monkeypatch, caplog):
        import logging

        from coordinator_api import main

        monkeypatch.setattr(main, "settings", self._settings(key=None, env="development"))
        with caplog.at_level(logging.ERROR, logger="coordinator_api.main"):
            main._log_receipt_signing_status()
        assert any("RECEIPT_SIGNING_KEY_HEX" in r.message for r in caplog.records)

    def test_nonproduction_with_key_stays_quiet(self, monkeypatch, caplog):
        import logging

        from coordinator_api import main

        monkeypatch.setattr(main, "settings", self._settings(key="ab" * 32, env="development"))
        with caplog.at_level(logging.INFO, logger="coordinator_api.main"):
            main._log_receipt_signing_status()
        assert not any(r.levelno >= logging.ERROR for r in caplog.records)
        assert any("Receipt signing: enabled" in r.message for r in caplog.records)


class TestAssertProductionConfig:
    """_assert_production_config must treat every production spelling as production.

    ``is_production()`` accepts ENVIRONMENT/APP_ENV/NODE_ENV values of both
    "production" and "prod". The assert used to compare only
    ``settings.environment == "production"``, so ``ENVIRONMENT=prod`` combined
    with ``TEST_MODE=true`` skipped the auth/test-mode gate and disabled
    AuthMiddleware with nothing objecting.
    """

    def _settings(self, *, env, test_mode=True, auth_enabled=True):
        from types import SimpleNamespace

        return SimpleNamespace(
            environment=env,
            test_mode=test_mode,
            auth_enabled=auth_enabled,
            fhe_enabled=False,
            fhe_allow_mock=True,
        )

    @pytest.fixture(autouse=True)
    def _clean_env(self, monkeypatch):
        for var in ("ENVIRONMENT", "APP_ENV", "NODE_ENV"):
            monkeypatch.delenv(var, raising=False)

    def test_env_prod_spelling_still_asserts(self, monkeypatch):
        from coordinator_api import main

        monkeypatch.setenv("ENVIRONMENT", "prod")
        monkeypatch.setattr(main, "settings", self._settings(env="prod", test_mode=True))
        with pytest.raises(RuntimeError, match="test_mode"):
            main._assert_production_config()

    def test_settings_only_production_still_asserts(self, monkeypatch):
        """A .env-file-only ``environment=production`` (no env var) still trips."""
        from coordinator_api import main

        monkeypatch.setattr(main, "settings", self._settings(env="production", test_mode=True))
        with pytest.raises(RuntimeError, match="test_mode"):
            main._assert_production_config()

    def test_prod_spelling_honors_auth_enabled_and_test_mode(self, monkeypatch):
        from coordinator_api import main

        monkeypatch.setenv("NODE_ENV", "prod")
        monkeypatch.setattr(main, "settings", self._settings(env="prod", test_mode=False, auth_enabled=True))
        main._assert_production_config()  # must not raise
