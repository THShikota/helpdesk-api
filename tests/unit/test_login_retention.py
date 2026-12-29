from datetime import UTC, datetime, timedelta, timezone
from unittest.mock import MagicMock, Mock

import pytest
from sqlalchemy.dialects import postgresql
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.core.config import Settings
from app.db.session import CommitOutcomeUnknownError
from app.db.targets import UnsafeDatabaseTarget
from app.repositories import login_attempts
from app.services import login_attempt_retention
from scripts import prune_login_attempts

NOW = datetime(2026, 12, 29, 12, tzinfo=UTC)


def test_prune_captures_one_utc_cutoff_and_commits_all_batches(monkeypatch) -> None:
    session = MagicMock(spec=Session)
    local = timezone(timedelta(hours=-3))
    clock = Mock(return_value=NOW.astimezone(local))
    delete_batch = Mock(side_effect=[login_attempt_retention.BATCH_SIZE, 3])
    monkeypatch.setattr(login_attempts, "database_time", clock)
    monkeypatch.setattr(login_attempts, "delete_batch_before", delete_batch)
    total = login_attempt_retention.prune_attempts(session, Settings(environment="test"))
    assert total == login_attempt_retention.BATCH_SIZE + 3
    clock.assert_called_once_with(session)
    for call in delete_batch.call_args_list:
        assert call.args[1] == NOW - timedelta(days=7) and call.args[1].tzinfo is UTC
        assert call.args[2] == login_attempt_retention.BATCH_SIZE
    session.commit.assert_called_once_with()
    session.rollback.assert_not_called()


def test_prune_rolls_back_when_a_later_batch_fails(monkeypatch) -> None:
    session = MagicMock(spec=Session)
    monkeypatch.setattr(login_attempts, "database_time", lambda _: NOW)
    failure = SQLAlchemyError("falha sintética")
    delete_batch = Mock(side_effect=[login_attempt_retention.BATCH_SIZE, failure])
    monkeypatch.setattr(login_attempts, "delete_batch_before", delete_batch)
    with pytest.raises(SQLAlchemyError, match="falha sintética"):
        login_attempt_retention.prune_attempts(session, Settings(environment="test"))
    session.rollback.assert_called_once_with()
    session.commit.assert_not_called()


def test_delete_batch_has_strict_cutoff_order_and_bounded_candidates() -> None:
    session = MagicMock(spec=Session)
    session.execute.return_value.scalar_one.return_value = 4
    assert login_attempts.delete_batch_before(session, NOW, 7) == 4
    stmt = session.execute.call_args.args[0].compile(dialect=postgresql.dialect())
    assert stmt.params == {"created_at_1": NOW, "param_1": 7}
    sql = str(stmt)
    assert "WHERE login_attempts.created_at < " in sql
    assert "ORDER BY login_attempts.created_at, login_attempts.id" in sql
    assert "LIMIT" in sql and "FOR UPDATE" in sql and "RETURNING login_attempts.id" in sql
    session.commit.assert_not_called()


def test_command_verifies_reset_identity_and_migration_head_before_deletion(monkeypatch) -> None:
    target = MagicMock()
    context = target.database.sessions.return_value
    session = context.__enter__.return_value
    connection = session.connection.return_value
    load = Mock(return_value=target)
    head = Mock()
    prune = Mock(return_value=7)
    order = Mock()
    order.attach_mock(target.require_reset_permission, "guard")
    order.attach_mock(target.verify, "identity")
    order.attach_mock(head, "head")
    order.attach_mock(prune, "prune")
    monkeypatch.setattr(prune_login_attempts, "load_database_target", load)
    monkeypatch.setattr(prune_login_attempts, "require_head", head)
    monkeypatch.setattr(prune_login_attempts, "prune_attempts", prune)
    assert prune_login_attempts.run() == 7
    load.assert_called_once_with(expected_environment="test")
    assert [call[0] for call in order.mock_calls] == ["guard", "identity", "head", "prune"]
    target.verify.assert_called_once_with(connection)
    head.assert_called_once_with(connection)
    target.database.dispose.assert_called_once_with()


def test_command_refuses_unsafe_target_and_never_deletes(monkeypatch) -> None:
    target = MagicMock()
    target.verify.side_effect = UnsafeDatabaseTarget("destino sintético divergente")
    prune = Mock()
    monkeypatch.setattr(prune_login_attempts, "load_database_target", lambda **_: target)
    monkeypatch.setattr(prune_login_attempts, "prune_attempts", prune)
    with pytest.raises(UnsafeDatabaseTarget):
        prune_login_attempts.run()
    prune.assert_not_called()
    target.database.dispose.assert_called_once_with()


@pytest.mark.parametrize(
    "outcome", [8, RuntimeError("fake-private"), CommitOutcomeUnknownError("fake-private")]
)
def test_command_sanitizes_outputs(monkeypatch, capsys, outcome) -> None:
    monkeypatch.setattr("sys.argv", ["prune_login_attempts"])
    action = (
        Mock(side_effect=outcome) if isinstance(outcome, Exception) else Mock(return_value=outcome)
    )
    monkeypatch.setattr(prune_login_attempts, "run", action)
    code = prune_login_attempts.main()
    streams = capsys.readouterr()
    assert "fake-private" not in streams.out + streams.err
    if isinstance(outcome, Exception):
        assert code == 1 and not streams.out
        if isinstance(outcome, CommitOutcomeUnknownError):
            assert "indeterminado" in streams.err
    else:
        assert code == 0 and streams.out.strip() == "Tentativas removidas: 8."
