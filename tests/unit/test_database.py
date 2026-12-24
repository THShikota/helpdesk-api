import os
import subprocess
import sys
from time import monotonic
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock

import certifi
import pytest
from pydantic import SecretStr
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import NullPool
from starlette.requests import Request

from app.api.dependencies import get_session
from app.core.config import Settings
from app.db.session import Database, DatabaseUnavailableError, configure_write_timeouts


def test_import_with_database_configuration_has_no_engine_creation() -> None:
    program = """
from unittest.mock import patch
with patch('sqlalchemy.create_engine', side_effect=AssertionError('unexpected engine')):
    from app.main import app
    assert app.state.database is not None
"""
    process = subprocess.run(
        [sys.executable, "-c", program],
        env={**os.environ, "DATABASE_URL": "postgresql://fake:fake@sample.example.neon.tech/db"},
        capture_output=True,
        timeout=20,
        check=False,
    )
    assert process.returncode == 0, process.stderr.decode(errors="replace")


def test_engine_is_lazy_and_configures_verified_neon_tls(monkeypatch: pytest.MonkeyPatch) -> None:
    factory = Mock(return_value=Mock(spec=Engine))
    monkeypatch.setattr("app.db.session.create_engine", factory)
    database = Database(
        Settings(
            database_url=SecretStr(
                "postgresql://fake:fake@sample.example.neon.tech/db?sslmode=require"
            )
        )
    )
    factory.assert_not_called()
    engine = database.engine
    assert database.engine is engine
    factory.assert_called_once()
    args, kwargs = factory.call_args
    assert args[0].drivername == "postgresql+psycopg"
    assert not args[0].query
    assert kwargs == {
        "isolation_level": "READ COMMITTED",
        "poolclass": NullPool,
        "hide_parameters": True,
        "connect_args": {
            "connect_timeout": 2,
            "sslmode": "verify-full",
            "sslrootcert": certifi.where(),
            "channel_binding": "require",
        },
    }
    assert database.sessions is database.sessions
    database.dispose()
    engine.dispose.assert_called_once()  # type: ignore[attr-defined]


def test_isolated_postgres_fixture_configuration(monkeypatch: pytest.MonkeyPatch) -> None:
    factory = Mock(return_value=Mock(spec=Engine))
    monkeypatch.setattr("app.db.session.create_engine", factory)
    database = Database(
        Settings(
            environment="test",
            database_url=SecretStr("postgresql://fake:fake@localhost/helpdesk_test"),
            database_sslmode="disable",
            database_channel_binding="disable",
        )
    )
    assert database.engine is factory.return_value
    assert factory.call_args.kwargs["connect_args"] == {
        "connect_timeout": 2,
        "sslmode": "disable",
        "channel_binding": "disable",
    }


def test_missing_database_settings_are_checked_at_point_of_use(settings: Settings) -> None:
    database = Database(settings)
    database.dispose()
    assert database.ping(monotonic() + 2) is False
    with pytest.raises(DatabaseUnavailableError, match="sem configuração"):
        database.sessions()


@pytest.mark.parametrize("should_fail", [False, True])
@pytest.mark.parametrize("in_transaction", [False, True])
def test_session_cleanup_checks_transaction_and_never_commits(
    should_fail: bool, in_transaction: bool
) -> None:
    session = MagicMock(spec=Session)
    session.__enter__.return_value = session
    session.in_transaction.return_value = in_transaction
    sessions = Mock(return_value=session)
    request = Request(
        {
            "type": "http",
            "app": SimpleNamespace(
                state=SimpleNamespace(database=(SimpleNamespace(sessions=sessions)))
            ),
        }
    )
    dependency = get_session(request)
    assert next(dependency) is session
    if should_fail:
        with pytest.raises(RuntimeError, match="falha simulada"):
            dependency.throw(RuntimeError("falha simulada"))
    else:
        with pytest.raises(StopIteration):
            next(dependency)
    sessions.assert_called_once()
    assert session.rollback.call_count == int(in_transaction)
    session.commit.assert_not_called()
    session.__exit__.assert_called_once()


def test_write_timeouts_are_transaction_local(settings: Settings) -> None:
    session = Mock(spec=Session)
    configure_write_timeouts(session, settings)
    statement, params = session.execute.call_args.args
    assert "set_config('lock_timeout', :lock, true)" in str(statement)
    assert "set_config('statement_timeout', :statement, true)" in str(statement)
    assert params == {"lock": "2s", "statement": "5s"}
    session.commit.assert_not_called()


def test_probe_runs_read_only_and_releases_connection(monkeypatch: pytest.MonkeyPatch) -> None:
    engine = Mock(spec=Engine)
    acquired = MagicMock()
    engine.connect.return_value = acquired
    connection = acquired.__enter__.return_value
    connection.execute.return_value.scalar_one.return_value = 1
    monkeypatch.setattr("app.db.session.create_engine", Mock(return_value=engine))
    database = Database(
        Settings(database_url=SecretStr("postgresql://fake:fake@localhost/helpdesk_test"))
    )
    assert database.ping(monotonic() - 1) is False
    engine.connect.assert_not_called()
    assert database.ping(monotonic() + 2)
    statements = [str(call.args[0]) for call in connection.execute.call_args_list]
    assert statements == [
        "SET TRANSACTION READ ONLY",
        "SELECT set_config('statement_timeout', :value, true)",
        "SELECT 1",
    ]
    acquired.__exit__.assert_called_once()
    connection.commit.assert_not_called()
