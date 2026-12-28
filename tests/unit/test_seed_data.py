from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock

import pytest
from sqlalchemy.orm import Session

from app.db import seed_data
from app.db.seed_data import INITIAL_CATEGORIES, INITIAL_SLA, AdminCredentials, SeedError
from app.domain.enums import TicketPriority, UserRole
from app.domain.identity import canonical_email
from app.models import Category, SLAPolicy, User
from scripts import bootstrap


def credentials() -> AdminCredentials:
    return AdminCredentials(" Pessoa Admin ", " OWNER@EXAMPLE.COM ", "fictitious-secret-for-test")


@pytest.mark.parametrize("value", ["", "     ", "too-short", "x" * 129])
def test_administrator_password_boundaries(value) -> None:
    with pytest.raises(SeedError, match="senha"):
        AdminCredentials("Pessoa", "admin@example.com", value)


def test_email_identity_and_credentials_are_not_logged() -> None:
    admin = credentials()
    assert admin.email == "owner@example.com"
    assert admin.name == "Pessoa Admin"
    assert admin.password not in repr(admin)
    assert canonical_email("  Cafe\u0301@EXAMPLE.COM\u00a0") == "café@example.com"
    with pytest.raises(SeedError, match="E-mail inválido"):
        AdminCredentials("Pessoa", "invalid-secret", admin.password)
    with pytest.raises(SeedError, match="nome"):
        AdminCredentials(" ", admin.email, admin.password)


def test_new_bootstrap_locks_hashes_inserts_verifies_and_does_not_commit() -> None:
    session = Mock(spec=Session)
    existing_category = INITIAL_CATEGORIES[0]
    # Admin ausente, e-mail livre, uma categoria presente, verificação final.
    session.scalar.side_effect = [None, None, 11, *([None] * 6), 42, *range(11, 18)]
    now = datetime(2026, 12, 24, tzinfo=UTC)
    policy_snapshot = Mock()
    policy_snapshot.all.return_value = []
    policy_time = Mock()
    policy_time.scalar_one.return_value = now
    verify_policies = Mock()
    verify_policies.all.return_value = [
        SimpleNamespace(priority=priority, is_active=True) for priority in INITIAL_SLA
    ]
    session.execute.side_effect = [Mock(), Mock(), policy_snapshot, policy_time, verify_policies]
    records: list[object] = []
    session.add_all.side_effect = lambda pending: records.extend(pending)

    def assign_identity(instance: User) -> None:
        instance.id = 42

    session.add.side_effect = assign_identity
    admin = credentials()
    summary = seed_data.initialize_data(session, admin)
    user = session.add.call_args.args[0]
    assert user.email == admin.email
    assert user.role is UserRole.ADMIN
    assert user.password_hash != admin.password
    assert user.password_hash.startswith("$argon2id$v=19$m=65536,t=3,p=4$")
    assert seed_data.PASSWORD_HASH.verify(admin.password, user.password_hash)
    assert summary == seed_data.SeedSummary(True, 6, 4)
    assert {row.name for row in records if isinstance(row, Category)} == (
        set(INITIAL_CATEGORIES) - {existing_category}
    )
    assert {
        row.priority: (row.first_response_minutes, row.resolution_minutes)
        for row in records
        if isinstance(row, SLAPolicy)
    } == INITIAL_SLA
    assert all(row.created_at == now for row in records if isinstance(row, SLAPolicy))
    lock_calls = session.execute.call_args_list[:2]
    assert [call.args[1]["domain"] for call in lock_calls] == [1, 2]
    assert "FOR UPDATE" in str(session.scalar.call_args_list[0].args[0])
    session.commit.assert_not_called()


def test_repeated_bootstrap_preserves_existing_records() -> None:
    session = Mock(spec=Session)
    session.scalar.return_value = 42
    session.execute.return_value.all.return_value = [
        SimpleNamespace(priority=priority, is_active=True) for priority in INITIAL_SLA
    ]
    assert seed_data.initialize_data(session, None) == seed_data.SeedSummary(False, 0, 0)
    session.add.assert_not_called()
    session.commit.assert_not_called()


@pytest.mark.parametrize("with_credentials", [True, False])
def test_bootstrap_conflict_or_missing_input_stops_before_seed(with_credentials) -> None:
    session = Mock(spec=Session)
    session.scalar.side_effect = [None, 11]
    with pytest.raises(SeedError):
        seed_data.initialize_data(session, credentials() if with_credentials else None)
    session.add.assert_not_called()
    session.add_all.assert_not_called()


def test_policy_history_without_active_version_aborts_bootstrap() -> None:
    session = Mock(spec=Session)
    session.scalar.return_value = 42
    session.execute.return_value.all.return_value = [
        SimpleNamespace(priority=TicketPriority.LOW, is_active=False)
    ]
    with pytest.raises(SeedError, match="sem versão ativa"):
        seed_data.initialize_data(session, None)
    session.commit.assert_not_called()


@pytest.mark.parametrize(
    ("responses", "missing"),
    [([None], "administrador"), ([42, None], "categorias"), ([42] * 8, "política")],
)
def test_readonly_verification_reports_missing_data(responses, missing) -> None:
    session = Mock(spec=Session)
    session.scalar.side_effect = responses
    session.execute.return_value.all.return_value = []
    with pytest.raises(SeedError, match=missing):
        seed_data.verify_initial_data(session)


def test_bootstrap_workflow_rolls_back_on_failure(monkeypatch) -> None:
    target = MagicMock()
    read_session = target.database.sessions.return_value.__enter__.return_value
    read_session.scalar.return_value = 12
    transaction = target.database.sessions.begin.return_value
    bad = Mock(side_effect=SeedError("falha simulada"))
    monkeypatch.setattr(bootstrap, "load_database_target", lambda: target)
    monkeypatch.setattr(bootstrap, "require_head", Mock())
    monkeypatch.setattr(bootstrap, "initialize_data", bad)
    with pytest.raises(SeedError, match="falha simulada"):
        bootstrap.run(verify_only=False)
    assert transaction.__exit__.call_args.args[0] is SeedError
    target.database.dispose.assert_called_once()


def test_verification_uses_readonly_and_no_write_session(monkeypatch) -> None:
    target = MagicMock()
    reader = target.database.sessions.return_value.__enter__.return_value
    verify = Mock()
    monkeypatch.setattr(bootstrap, "load_database_target", lambda: target)
    monkeypatch.setattr(bootstrap, "require_head", Mock())
    monkeypatch.setattr(bootstrap, "verify_initial_data", verify)
    assert bootstrap.run(verify_only=True) == "Dados iniciais verificados."
    assert (
        str(reader.connection.return_value.execute.call_args.args[0]) == "SET TRANSACTION READ ONLY"
    )
    target.database.sessions.begin.assert_not_called()
    verify.assert_called_once_with(reader)


def test_bootstrap_requires_interactive_prompt(monkeypatch) -> None:
    monkeypatch.setattr("scripts.bootstrap.sys.stdin", SimpleNamespace(isatty=lambda: False))
    with pytest.raises(SeedError, match="terminal interativo"):
        bootstrap.prompt_admin()
