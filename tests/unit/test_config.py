from typing import Any

import pytest
from pydantic import SecretStr, ValidationError

from app.core.config import Settings, parse_database_url


def test_defaults_and_environment_loading(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("APP_NAME", "HelpDesk de testes")
    monkeypatch.setenv("ENVIRONMENT", "test")
    monkeypatch.setenv("DATABASE_URL", "")
    monkeypatch.setenv("CORS_ORIGINS", '["http://localhost:3000"]')
    settings = Settings()
    assert settings.app_name == "HelpDesk de testes"
    assert settings.environment == "test"
    assert settings.database_url is None
    assert settings.cors_origins == ("http://localhost:3000",)
    assert settings.api_prefix == "/api/v1"
    assert settings.request_body_limit_bytes == 65_536
    assert settings.readiness_timeout_seconds == 2
    assert settings.database_lock_timeout_seconds == 2
    assert settings.database_write_statement_timeout_seconds == 5


@pytest.mark.parametrize(
    "overrides",
    [
        {"environment": "unknown"},
        {"environment": "production", "debug": True},
        {"environment": "production", "log_level": "DEBUG"},
        {"environment": "production", "database_sslmode": "disable"},
        {"environment": "production", "cors_origins": ("http://localhost",)},
        {"cors_origins": ("*",)},
        {"cors_origins": ("https://example.invalid/path",)},
        {"cors_origins": ("https://example.invalid:0",)},
        {"api_prefix": "/api/v2"},
        {"request_body_limit_bytes": 65_537},
        {"readiness_timeout_seconds": float("inf")},
        {"database_connect_timeout_seconds": 1},
    ],
)
def test_rejects_invalid_configuration(overrides: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        Settings(**overrides)


@pytest.mark.parametrize(
    "url",
    [
        "sqlite://",
        "not-a-url-with-private-marker",
        "postgresql://user:private-marker@host:wrong/db",
        "postgresql://user:private-marker@host/db?host=other",
        "postgresql://user:private-marker@sample-pooler.example.neon.tech/db",
    ],
)
def test_invalid_urls_are_redacted(url: str) -> None:
    with pytest.raises(ValidationError) as error:
        Settings(database_url=SecretStr(url))
    assert "private-marker" not in str(error.value)


def test_normalizes_provider_url_and_masks_credentials() -> None:
    settings = Settings(
        database_url=SecretStr(
            "postgres://person:private%40marker@sample.example.neon.tech/db"
            "?sslmode=require&channel_binding=require"
        )
    )
    assert settings.database_url is not None
    url = parse_database_url(settings.database_url)
    assert url.drivername == "postgresql+psycopg"
    assert url.password == "private@marker"
    assert not url.query
    assert "private" not in repr(settings)
    assert "private" not in settings.model_dump_json()


@pytest.mark.parametrize(
    "overrides",
    [
        {"database_sslmode": "disable"},
        {"database_sslrootcert": "system"},
        {"database_channel_binding": "disable"},
    ],
)
def test_neon_requires_verified_tls(overrides: dict[str, Any]) -> None:
    with pytest.raises(ValidationError, match="Certifi"):
        Settings(
            database_url=SecretStr("postgresql://fake:fake@sample.example.neon.tech/db"),
            **overrides,
        )
