from typing import Literal, Self
from urllib.parse import urlsplit

from pydantic import Field, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy.engine import URL, make_url
from sqlalchemy.exc import ArgumentError

Environment = Literal["development", "test", "production"]
LogLevel = Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"]


def parse_database_url(value: SecretStr) -> URL:
    try:
        url = make_url(value.get_secret_value())
    except (ArgumentError, ValueError):
        raise ValueError("DATABASE_URL inválida.") from None

    if (
        url.drivername not in {"postgres", "postgresql", "postgresql+psycopg"}
        or not url.host
        or not url.database
        or not url.username
        or set(url.query) - {"sslmode", "sslrootcert", "channel_binding", "connect_timeout"}
    ):
        raise ValueError("DATABASE_URL deve identificar um banco PostgreSQL com host direto.")
    return url.set(drivername="postgresql+psycopg", query={})


def is_neon_host(url: URL) -> bool:
    return bool(url.host and url.host.lower().rstrip(".").endswith(".neon.tech"))


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        case_sensitive=False, env_ignore_empty=True, hide_input_in_errors=True, frozen=True
    )

    app_name: str = Field(default="HelpDesk API", min_length=1)
    app_version: str = Field(default="0.1.0", min_length=1)
    environment: Environment = "development"
    debug: bool = False
    log_level: LogLevel = "INFO"
    api_prefix: Literal["/api/v1"] = "/api/v1"
    database_url: SecretStr | None = None
    database_sslmode: Literal["verify-full", "disable"] = "verify-full"
    database_sslrootcert: Literal["certifi", "system"] = "certifi"
    database_channel_binding: Literal["require", "prefer", "disable"] = "prefer"
    database_connect_timeout_seconds: int = Field(default=2, ge=2)
    cors_origins: tuple[str, ...] = ()
    request_body_limit_bytes: int = Field(default=65_536, ge=1, le=65_536)
    readiness_timeout_seconds: float = Field(default=2, gt=0, allow_inf_nan=False)
    database_lock_timeout_seconds: int = Field(default=2, gt=0)
    database_write_statement_timeout_seconds: int = Field(default=5, gt=0)

    @model_validator(mode="after")
    def validate_environment(self) -> Self:
        if self.environment == "production":
            if self.debug or self.log_level == "DEBUG":
                raise ValueError("Produção exige debug desabilitado.")
            if self.database_sslmode != "verify-full":
                raise ValueError("Produção exige TLS com verificação de identidade.")
        for origin in self.cors_origins:
            parsed = urlsplit(origin)
            schemes = {"https"} if self.environment == "production" else {"http", "https"}
            if (
                parsed.scheme not in schemes
                or not parsed.hostname
                or "*" in origin
                or parsed.username is not None
                or parsed.path
                or parsed.query
                or parsed.fragment
            ):
                raise ValueError("CORS exige esquema, host e porta opcional na origem.")
            # Consultar a porta também valida seu formato e intervalo.
            if parsed.port == 0:
                raise ValueError("A porta de origem CORS é inválida.")

        if self.database_url is not None:
            url = parse_database_url(self.database_url)
            if is_neon_host(url):
                assert url.host is not None
                if url.host.lower().split(".")[0].endswith("-pooler"):
                    raise ValueError("A configuração Neon exige conexão direta.")
                if (
                    self.database_sslmode != "verify-full"
                    or self.database_sslrootcert != "certifi"
                    or self.database_channel_binding == "disable"
                ):
                    raise ValueError("Neon exige TLS verificado, Certifi e channel binding.")
        return self
