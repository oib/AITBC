"""#3418 pins: ISLAND_MEMBERS / CORS_ORIGINS as plain comma-separated env
values must not crash ``Settings()``.

pydantic-settings JSON-decodes complex (list) fields from env, so the
documented ``ISLAND_MEMBERS=node1,node2`` form raised SettingsError at
import — the service could not boot with its own documented config. Both
fields are now raw strings parsed by ``*_list`` properties, the same fix
#3078 gave ``allowed_hosts``.
"""

from __future__ import annotations

from agent_app.config import Settings, validated_cors_origins


def test_island_members_plain_csv_loads(monkeypatch) -> None:
    monkeypatch.setenv("ISLAND_MEMBERS", "node1,node2, node3 ")
    settings = Settings()
    assert settings.island_members_list == ["node1", "node2", "node3"]


def test_island_members_unset_is_empty(monkeypatch) -> None:
    monkeypatch.delenv("ISLAND_MEMBERS", raising=False)
    settings = Settings()
    assert settings.island_members_list == []


def test_cors_origins_plain_csv_loads(monkeypatch) -> None:
    monkeypatch.setenv("CORS_ORIGINS", "https://a.example,https://b.example")
    settings = Settings()
    assert settings.cors_origins_list == ["https://a.example", "https://b.example"]
    # The wildcard guard still sees the parsed list.
    validated_cors_origins(settings.cors_origins_list)


def test_cors_origins_default_is_localhost_dev(monkeypatch) -> None:
    monkeypatch.delenv("CORS_ORIGINS", raising=False)
    settings = Settings()
    assert settings.cors_origins_list == ["http://localhost:8107", "http://127.0.0.1:8107"]
