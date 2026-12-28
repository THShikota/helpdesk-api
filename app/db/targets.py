from dataclasses import dataclass
from typing import cast

from psycopg import Connection as PsycopgConnection
from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy import Connection, text
from sqlalchemy.engine import URL

from app.core.config import Environment, Settings, is_neon_host, parse_database_url
from app.db.session import Database

DATABASE_NAMES: dict[Environment, str] = {
    "development": "helpdesk_dev",
    "test": "helpdesk_test",
    "production": "helpdesk_prod",
}


class UnsafeDatabaseTarget(RuntimeError):
    """A configuração ou a identidade verificada não autoriza a operação."""


class TestDatabaseSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="TEST_", env_ignore_empty=True, hide_input_in_errors=True, frozen=True
    )

    database_url: SecretStr
    database_host: str = Field(min_length=1)
    database_role: str = Field(min_length=1)
    database_port: int = Field(default=5432, ge=1, le=65_535)
    database_sslmode: str = "verify-full"
    database_sslrootcert: str = "certifi"
    database_channel_binding: str = "prefer"
    allow_database_reset: bool = False


def _endpoint(host: str | None, port: int | None) -> tuple[str, int]:
    return (host or "").rstrip(".").lower(), 5432 if port is None else port


@dataclass(frozen=True)
class DatabaseTarget:
    database: Database
    url: URL
    allow_reset: bool = False

    def require_reset_permission(self) -> None:
        if self.database.settings.environment != "test" or not self.allow_reset:
            raise UnsafeDatabaseTarget("Limpeza exige ambiente de teste e autorização explícita.")

    def verify(self, connection: Connection) -> None:
        driver = cast(
            "PsycopgConnection[tuple[object, ...]]", connection.connection.driver_connection
        )
        if _endpoint(driver.info.host, driver.info.port) != _endpoint(self.url.host, self.url.port):
            raise UnsafeDatabaseTarget("O endpoint conectado diverge do destino autorizado.")
        if (
            self.database.settings.database_sslmode == "verify-full"
            and not driver.pgconn.ssl_in_use
        ):
            raise UnsafeDatabaseTarget("A conexão não confirmou TLS.")

        identity = connection.execute(
            text(
                "SELECT current_database(), current_user, session_user, "
                "current_setting('server_version_num')::integer, "
                "current_setting('server_encoding'), "
                "current_schema(), EXISTS (SELECT 1 FROM pg_catalog.pg_collation "
                "WHERE collname = 'und-x-icu' AND collnamespace = 'pg_catalog'::regnamespace "
                "AND collprovider = 'i' AND collisdeterministic)"
            )
        ).one()
        database, current_role, session_role, version, encoding, schema, unicode_collation = (
            identity
        )
        if (
            database != self.url.database
            or current_role != self.url.username
            or session_role != self.url.username
            or version // 10000 != 17
            or encoding != "UTF8"
            or schema != "public"
            or not unicode_collation
        ):
            raise UnsafeDatabaseTarget(
                "Banco, role, versão, codificação, schema ou collation divergente do esperado."
            )


def load_database_target(
    settings: Settings | None = None,
    *,
    expected_environment: Environment | None = None,
    test_settings: TestDatabaseSettings | None = None,
) -> DatabaseTarget:
    settings = settings if settings is not None else Settings()
    if expected_environment is not None and settings.environment != expected_environment:
        raise UnsafeDatabaseTarget("O ambiente configurado diverge do ambiente solicitado.")
    allow_reset = False
    if settings.environment == "test":
        profile = test_settings if test_settings is not None else TestDatabaseSettings()
        url = parse_database_url(profile.database_url)
        if (
            _endpoint(url.host, url.port) != _endpoint(profile.database_host, profile.database_port)
            or url.username != profile.database_role
        ):
            raise UnsafeDatabaseTarget("URL de teste diverge do endpoint ou da role autorizada.")
        if settings.database_url is not None:
            other = parse_database_url(settings.database_url)
            if (
                other == url
                or (
                    is_neon_host(url)
                    and _endpoint(other.host, other.port) == _endpoint(url.host, url.port)
                )
                or (other.password is not None and other.password == url.password)
            ):
                raise UnsafeDatabaseTarget("A conexão de teste deve ser exclusiva.")
        settings = Settings.model_validate(
            {
                **settings.model_dump(),
                "database_url": profile.database_url,
                "database_sslmode": profile.database_sslmode,
                "database_sslrootcert": profile.database_sslrootcert,
                "database_channel_binding": profile.database_channel_binding,
            }
        )
        allow_reset = profile.allow_database_reset
    else:
        if settings.database_url is None:
            raise UnsafeDatabaseTarget("Configure a conexão exclusiva do ambiente.")
        url = parse_database_url(settings.database_url)

    if url.database != DATABASE_NAMES[settings.environment]:
        raise UnsafeDatabaseTarget("O nome do banco diverge do ambiente autorizado.")
    return DatabaseTarget(Database(settings), url, allow_reset)
