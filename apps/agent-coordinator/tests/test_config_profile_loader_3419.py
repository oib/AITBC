"""#3419 pins — config profile loader crash, dead values, stray .env.

``ConfigLoader.load_config()`` runs at import and used to ``setattr`` every
profile value onto ``settings`` with no type check. ``ENVIRONMENT=production``
set ``allowed_hosts`` — a ``str`` field — to a ``list``, so
``allowed_hosts_list`` crashed on ``.split`` when main.py built
``TrustedHostMiddleware``. Profiles also "set" a dozen fields nothing reads
(debug/log_level/redis_url/enable_metrics/heartbeat_interval/
cleanup_interval/reload), and ``env_file=".env"`` resolved against the unit's
WorkingDirectory, letting a stray ``.env`` silently flip security settings.

Now: profiles carry only the fields main.py actually consumes
(cors_origins/allowed_hosts), ``load_config`` coerces list<->str and skips
any value whose type does not match the field, ``env_file=None``, and the
dead helpers (ConfigUtils, get_redis_config, get_logging_config) are gone.
"""

from __future__ import annotations


import pytest

pytest.importorskip("fastapi", reason="agent-coordinator app dependencies not installed")

from agent_app import config as config_mod  # noqa: E402
from agent_app.config import (  # noqa: E402
    ConfigLoader,
    Environment,
    EnvironmentConfig,
    Settings,
    settings,
)

_READ_FIELDS = {"cors_origins", "allowed_hosts"}


class TestProfileDictsTrimmed:
    def test_only_runtime_read_fields(self) -> None:
        for cfg in (
            EnvironmentConfig.get_development_config(),
            EnvironmentConfig.get_testing_config(),
            EnvironmentConfig.get_staging_config(),
            EnvironmentConfig.get_production_config(),
        ):
            assert set(cfg) <= _READ_FIELDS

    def test_dead_helpers_removed(self) -> None:
        assert not hasattr(config_mod, "ConfigUtils")
        assert not hasattr(ConfigLoader, "get_redis_config")
        assert not hasattr(ConfigLoader, "get_logging_config")


class TestLoadConfigTypeSafety:
    def test_production_profile_no_longer_crashes_allowed_hosts(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """ENVIRONMENT=production sets allowed_hosts (a str field) from a
        list profile value — coerced to a comma string, and
        ``allowed_hosts_list`` must not raise."""
        saved = (settings.environment, settings.cors_origins, settings.allowed_hosts)
        monkeypatch.setattr(settings, "environment", Environment.PRODUCTION)
        try:
            ConfigLoader.load_config()
            assert settings.allowed_hosts_list == ["aitbc.com", "www.aitbc.com"]
        finally:
            (
                settings.environment,
                settings.cors_origins,
                settings.allowed_hosts,
            ) = saved

    def test_type_mismatch_is_skipped_not_set(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """A profile value whose type does not match the field is skipped
        with a warning instead of being setattr'd onto settings."""
        monkeypatch.setattr(
            EnvironmentConfig,
            "get_production_config",
            staticmethod(lambda: {"port": "not-an-int", "allowed_hosts": ["ok.example.com"]}),
        )
        saved = (settings.environment, settings.port, settings.allowed_hosts)
        monkeypatch.setattr(settings, "environment", Environment.PRODUCTION)
        try:
            ConfigLoader.load_config()
            assert settings.port == saved[1]
            assert settings.allowed_hosts_list == ["ok.example.com"]
        finally:
            settings.environment, settings.port, settings.allowed_hosts = saved

    def test_coerce_profile_value_both_directions(self) -> None:
        assert ConfigLoader._coerce_profile_value("a,b", ["a", "b"]) == "a,b"
        assert ConfigLoader._coerce_profile_value(["a", "b"], "a, b") == ["a", "b"]
        assert ConfigLoader._coerce_profile_value(5, "x") == "x"
        assert ConfigLoader._coerce_profile_value("s", 5) == 5


class TestNoStrayDotEnv:
    def test_settings_ignores_dotenv_in_cwd(self, tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
        """env_file=None: a .env next to the working directory must not feed
        Settings — a stray file could otherwise flip AGENT_MSG_SIGNATURE_MODE."""
        (tmp_path / ".env").write_text("AGENT_MSG_SIGNATURE_MODE=disabled\nSECRET_KEY=dotenv-secret\n")
        monkeypatch.chdir(tmp_path)
        monkeypatch.delenv("AGENT_MSG_SIGNATURE_MODE", raising=False)
        monkeypatch.delenv("SECRET_KEY", raising=False)
        s = Settings()
        assert s.agent_msg_signature_mode == "enforce"
        assert s.secret_key != "dotenv-secret"

    def test_env_vars_still_win(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("AGENT_MSG_SIGNATURE_MODE", "advisory")
        assert Settings().agent_msg_signature_mode == "advisory"
        monkeypatch.delenv("AGENT_MSG_SIGNATURE_MODE")
