from collections.abc import Iterator
from contextlib import contextmanager, suppress
from functools import cached_property
from threading import Lock
from time import monotonic
from typing import Any

import certifi
from sqlalchemy import Engine, create_engine, text
from sqlalchemy.exc import DBAPIError, IntegrityError, OperationalError, SQLAlchemyError
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import NullPool

from app.core.config import Settings, is_neon_host, parse_database_url


class DatabaseUnavailableError(RuntimeError):
    """A infraestrutura de banco ainda não está disponível para uso."""


class CommitOutcomeUnknownError(DatabaseUnavailableError):
    """A conexão caiu sem confirmar o resultado da escrita."""


def is_connection_failure(error: DBAPIError) -> bool:
    state: str | None = getattr(error.orig, "sqlstate", None)
    return (
        error.connection_invalidated
        or bool(state and state.startswith("08"))
        or (isinstance(error, OperationalError) and state is None)
    )


def is_transient_database_error(error: DBAPIError) -> bool:
    return is_connection_failure(error) or getattr(error.orig, "sqlstate", None) in {
        "40001",
        "40P01",
        "55P03",
        "57014",
    }


def commit_write(session: Session) -> None:
    try:
        session.commit()
    except DBAPIError as exc:
        if is_connection_failure(exc):
            raise CommitOutcomeUnknownError(
                "Não foi possível confirmar o resultado do commit."
            ) from None
        raise


@contextmanager
def write_transaction(session: Session, settings: Settings) -> Iterator[None]:
    try:
        configure_write_timeouts(session, settings)
        yield
        commit_write(session)
    except Exception:
        with suppress(SQLAlchemyError):
            session.rollback()
        raise


def is_unique_violation(error: IntegrityError, *, table: str, constraint: str) -> bool:
    diagnostic = getattr(error.orig, "diag", None)
    return (
        getattr(error.orig, "sqlstate", None) == "23505"
        and getattr(diagnostic, "table_name", None) == table
        and getattr(diagnostic, "constraint_name", None) == constraint
    )


class Database:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self._engine_lock = Lock()

    @cached_property
    def _initialized_engine(self) -> Engine:
        settings = self.settings
        if settings.database_url is None:
            raise DatabaseUnavailableError("Banco de dados sem configuração.")
        url = parse_database_url(settings.database_url)
        connect_args: dict[str, Any] = {
            "connect_timeout": settings.database_connect_timeout_seconds,
            "sslmode": settings.database_sslmode,
            "channel_binding": (
                "require" if is_neon_host(url) else settings.database_channel_binding
            ),
        }
        if settings.database_sslmode == "verify-full":
            connect_args["sslrootcert"] = (
                certifi.where() if settings.database_sslrootcert == "certifi" else "system"
            )
        return create_engine(
            url,
            connect_args=connect_args,
            isolation_level="READ COMMITTED",
            poolclass=NullPool,
            hide_parameters=True,
        )

    @property
    def engine(self) -> Engine:
        with self._engine_lock:
            return self._initialized_engine

    @cached_property
    def sessions(self) -> sessionmaker[Session]:
        return sessionmaker(bind=self.engine, autobegin=True)

    def dispose(self) -> None:
        # O encerramento da aplicação não deve criar um engine que ficou sem uso.
        with self._engine_lock:
            if "_initialized_engine" in self.__dict__:
                self._initialized_engine.dispose()

    def ping(self, deadline: float) -> bool:
        if self.settings.database_url is None or monotonic() >= deadline:
            return False
        with self.engine.connect() as connection:
            remaining_ms = int((deadline - monotonic()) * 1000)
            if remaining_ms <= 0:
                return False
            connection.execute(text("SET TRANSACTION READ ONLY"))
            connection.execute(
                text("SELECT set_config('statement_timeout', :value, true)"),
                {"value": f"{remaining_ms}ms"},
            )
            result = connection.execute(text("SELECT 1")).scalar_one()
        return bool(result == 1 and monotonic() <= deadline)


def configure_write_timeouts(session: Session, settings: Settings) -> None:
    """Aplica limites locais à transação de escrita controlada pelo serviço."""
    session.execute(
        text(
            "SELECT set_config('lock_timeout', :lock, true), "
            "set_config('statement_timeout', :statement, true)"
        ),
        {
            "lock": f"{settings.database_lock_timeout_seconds}s",
            "statement": f"{settings.database_write_statement_timeout_seconds}s",
        },
    )
