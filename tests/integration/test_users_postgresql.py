from base64 import urlsafe_b64encode
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import UTC, datetime
from ipaddress import ip_address
from threading import Barrier, Event

import pytest
from pydantic import SecretStr
from sqlalchemy import delete, select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from app.core.config import Settings
from app.core.security.accounts import AccountKeys
from app.core.security.passwords import PASSWORD_HASH
from app.core.security.tokens import AccessTokenClaims, AccessTokens
from app.db.locks import ADMINISTRATION_LOCK, lock_domain
from app.db.session import Database
from app.domain.auth import AuthenticationError, AuthFailure
from app.domain.enums import HistoryEvent, HistoryVisibility, TicketPriority, TicketStatus, UserRole
from app.domain.users import UserFailure, UserManagementError
from app.models import Category, LoginAttempt, Ticket, TicketHistory, User
from app.repositories import users
from app.schemas.auth import LoginInput, PasswordChangeInput
from app.schemas.users import UserCreate, UserFilters, UserProfilePatch, UserResponse
from app.services import auth
from app.services import users as admin

pytestmark = pytest.mark.postgres_integration
PASSWORD = "Senha-Original-Sintetica"
NEW_PASSWORD = "Nova-Senha-Sintetica"


def _synthetic_key(offset: int) -> SecretStr:
    return SecretStr(urlsafe_b64encode(bytes(range(offset, offset + 32))).decode().rstrip("="))


@dataclass(frozen=True)
class AdminScenario:
    database: Database
    settings: Settings
    first: AccessTokenClaims
    second: AccessTokenClaims
    agent: AccessTokenClaims
    requester: AccessTokenClaims


@pytest.fixture
def scenario(isolated_database):
    target, _ = isolated_database
    target.require_reset_permission()
    database = target.database
    settings = Settings(
        environment="test",
        jwt_secret=_synthetic_key(0),
        jwt_issuer="https://issuer.example.invalid",
        jwt_audience="helpdesk-users-integration",
        account_hmac_key=_synthetic_key(32),
        database_lock_timeout_seconds=15,
        database_write_statement_timeout_seconds=20,
    )
    tokens = AccessTokens(settings)
    stored = PASSWORD_HASH.hash(PASSWORD)
    try:
        with database.sessions() as session:
            rows = [
                User(
                    name=f"Pessoa {i}",
                    email=f"person{i}@example.com",
                    role=role,
                    password_hash=stored,
                )
                for i, role in enumerate(
                    (UserRole.ADMIN, UserRole.ADMIN, UserRole.AGENT, UserRole.REQUESTER), 1
                )
            ]
            session.add_all(rows)
            session.flush()
            identities = [tokens.validate(tokens.issue(row.id, row.token_version)) for row in rows]
            session.commit()
        yield AdminScenario(database, settings, *identities)
    finally:
        with database.sessions.begin() as session:
            for model in (TicketHistory, Ticket, Category, LoginAttempt, User):
                session.execute(delete(model))


def _new(email: str) -> UserCreate:
    return UserCreate(
        name="Pessoa Integração", email=email, role=UserRole.REQUESTER, password=SecretStr(PASSWORD)
    )


def _patch(email: str) -> UserProfilePatch:
    return UserProfilePatch.model_validate({"email": email})


def _parallel(database: Database, *actions: Callable[[Session], UserResponse]):
    start = Barrier(len(actions), timeout=15)

    def run(action: Callable[[Session], UserResponse]) -> UserResponse | UserFailure:
        with database.sessions() as session:
            start.wait()
            try:
                return action(session)
            except UserManagementError as exc:
                return exc.reason

    with ThreadPoolExecutor(max_workers=len(actions)) as pool:
        return list(pool.map(run, actions))


def test_user_is_persisted_canonically_and_verifiable_in_a_new_session(scenario):
    with scenario.database.sessions() as session:
        created = admin.create_user(
            session, scenario.settings, scenario.first, _new(" PÉSSOA@EXAMPLE.COM ")
        )
    with scenario.database.sessions() as session:
        assert admin.get_user(session, created.id).email == "péssoa@example.com"
        page = admin.list_users(session, UserFilters(role=UserRole.REQUESTER, page_size=1))
        assert page.pagination.total_items == 2 and len(page.items) == 1
        beyond = admin.list_users(session, UserFilters(role=UserRole.REQUESTER, page=3))
        assert beyond.items == [] and beyond.pagination.total_items == 2
        row = users.get_user(session, created.id)
        assert row is not None and row.is_active and row.token_version == 1
        assert row.deactivated_at is None and PASSWORD_HASH.verify(PASSWORD, row.password_hash)
        with pytest.raises(UserManagementError, match="EMAIL_ALREADY_EXISTS"):
            admin.create_user(
                session, scenario.settings, scenario.second, _new("péssoa@example.com")
            )


@pytest.mark.parametrize("operation", ["create", "update"])
def test_concurrent_canonical_email_conflict_maps_the_database_constraint(scenario, operation):
    def write(session: Session, actor, target, email):
        if operation == "create":
            return admin.create_user(session, scenario.settings, actor, _new(email))
        return admin.update_profile(
            session, scenario.settings, actor, target.user_id, _patch(email)
        )

    left, right = " DESTINO@EXAMPLE.COM ", "destino@example.com"
    results = _parallel(
        scenario.database,
        lambda session: write(session, scenario.first, scenario.agent, left),
        lambda session: write(session, scenario.second, scenario.requester, right),
    )
    assert results.count(UserFailure.DUPLICATE_EMAIL) == 1
    assert sum(isinstance(result, UserResponse) for result in results) == 1
    with scenario.database.sessions() as session:
        matching = session.scalars(select(User).where(User.email == right)).all()
        assert len(matching) == 1 and matching[0].token_version == (
            1 if operation == "create" else 2
        )


@pytest.mark.parametrize("actions", [("role", "role"), ("disable", "disable"), ("role", "disable")])
def test_concurrent_removals_preserve_an_active_admin(scenario, actions):
    def remove(session: Session, actor, action):
        if action == "role":
            return admin.change_role(
                session, scenario.settings, actor, actor.user_id, UserRole.AGENT
            )
        return admin.change_activation(session, scenario.settings, actor, actor.user_id, False)

    results = _parallel(
        scenario.database,
        lambda session: remove(session, scenario.first, actions[0]),
        lambda session: remove(session, scenario.second, actions[1]),
    )
    assert results.count(UserFailure.LAST_ACTIVE_ADMIN) == 1
    assert sum(isinstance(result, UserResponse) for result in results) == 1
    with scenario.database.sessions() as session:
        remaining = session.scalars(
            select(User).where(User.role == UserRole.ADMIN, User.is_active)
        ).all()
        assert len(remaining) == 1 and remaining[0].token_version == 1


def test_role_and_activation_concurrently_increment_version_without_lost_updates(scenario):
    target = scenario.requester.user_id
    results = _parallel(
        scenario.database,
        lambda session: admin.change_role(
            session, scenario.settings, scenario.first, target, UserRole.AGENT
        ),
        lambda session: admin.change_activation(
            session, scenario.settings, scenario.second, target, False
        ),
    )
    assert all(isinstance(result, UserResponse) for result in results)
    with scenario.database.sessions() as session:
        row = users.get_user(session, target)
        assert row is not None and row.role == UserRole.AGENT and not row.is_active
        assert row.token_version == 3 and row.deactivated_at is not None
        admin.change_activation(session, scenario.settings, scenario.first, target, True)
        with pytest.raises(AuthenticationError, match="TOKEN_REVOKED"):
            auth.identify_user(session, scenario.requester)
        assert users.get_user(session, target).token_version == 3


@pytest.mark.parametrize(
    "status", [TicketStatus.OPEN, TicketStatus.IN_PROGRESS, TicketStatus.WAITING_REQUESTER]
)
def test_agent_protection_and_reactivation_preserve_persisted_links(scenario, status):
    target = scenario.agent.user_id
    now = datetime.now(UTC)
    with scenario.database.sessions() as session:
        category = Category(name="Categoria sintética")
        session.add(category)
        session.flush()
        ticket = Ticket(
            title="Chamado sintético",
            description="Descrição do chamado sintético",
            requester_id=scenario.requester.user_id,
            assigned_agent_id=target,
            category_id=category.id,
            status=status,
            priority=TicketPriority.LOW,
            assigned_at=now,
            created_at=now,
            updated_at=now,
            started_at=now if status != TicketStatus.OPEN else None,
        )
        session.add(ticket)
        session.flush()
        history = TicketHistory(
            ticket_id=ticket.id,
            actor_id=target,
            event_type=HistoryEvent.TICKET_ASSIGNED,
            visibility=HistoryVisibility.INTERNAL,
        )
        session.add(history)
        session.flush()
        ticket_id, history_id = ticket.id, history.id
        session.commit()
        with pytest.raises(UserManagementError, match="USER_HAS_ACTIVE_TICKETS"):
            admin.change_role(session, scenario.settings, scenario.first, target, UserRole.ADMIN)
        with pytest.raises(UserManagementError, match="USER_HAS_ACTIVE_TICKETS"):
            admin.change_activation(session, scenario.settings, scenario.first, target, False)
        ticket = session.get(Ticket, ticket_id)
        ticket.status = TicketStatus.RESOLVED
        ticket.resolved_at = now
        ticket.resolution_description = "Resolução sintética para integração"
        session.commit()
        assert not admin.change_activation(
            session, scenario.settings, scenario.first, target, False
        ).is_active
        assert admin.change_activation(
            session, scenario.settings, scenario.first, target, True
        ).is_active
        assert session.get(Ticket, ticket_id).assigned_agent_id == target
        assert session.get(TicketHistory, history_id).actor_id == target
        assert users.get_user(session, target).token_version == 2


def test_login_revalidates_email_after_administrative_mutation(scenario, monkeypatch):
    target = scenario.agent.user_id
    get_user = users.get_user
    reaching_lock = Event()

    def watch(session, id, *, lock=False):
        if lock and id == target:
            reaching_lock.set()
        return get_user(session, id, lock=lock)

    monkeypatch.setattr(users, "get_user", watch)

    def login_with_old_email():
        with scenario.database.sessions() as session, pytest.raises(AuthenticationError) as err:
            auth.login(
                session,
                scenario.settings,
                LoginInput(username="person3@example.com", password=SecretStr(PASSWORD)),
                ip_address("192.0.2.40"),
                AccessTokens(scenario.settings),
                AccountKeys(scenario.settings),
            )
        return err.value.reason

    with ThreadPoolExecutor(max_workers=1) as pool, scenario.database.sessions() as writer:
        users.lock_users(writer, scenario.first.user_id, target)
        login_result = pool.submit(login_with_old_email)
        assert reaching_lock.wait(15)
        admin.update_profile(
            writer, scenario.settings, scenario.first, target, _patch("new-agent@example.com")
        )
        assert login_result.result(timeout=15) == AuthFailure.INVALID_CREDENTIALS


def test_password_change_and_administrative_edit_use_latest_token_version(scenario, monkeypatch):
    target = scenario.agent.user_id
    original_lock = users.lock_users
    reaching_lock = Event()

    def watch(session, *ids):
        reaching_lock.set()
        return original_lock(session, *ids)

    monkeypatch.setattr(users, "lock_users", watch)

    def change_email():
        with scenario.database.sessions() as session:
            return admin.update_profile(
                session,
                scenario.settings,
                scenario.first,
                target,
                _patch("agent-updated@example.com"),
            )

    with ThreadPoolExecutor(max_workers=1) as pool, scenario.database.sessions() as writer:
        users.get_user(writer, target, lock=True)
        future = pool.submit(change_email)
        assert reaching_lock.wait(15)
        auth.change_password(
            writer,
            scenario.settings,
            scenario.agent,
            PasswordChangeInput(
                current_password=SecretStr(PASSWORD),
                new_password=SecretStr(NEW_PASSWORD),
            ),
        )
        assert future.result(timeout=15).email == "agent-updated@example.com"
    with scenario.database.sessions() as session:
        row = users.get_user(session, target)
        assert row.token_version == 3 and PASSWORD_HASH.verify(NEW_PASSWORD, row.password_hash)
        with pytest.raises(AuthenticationError, match="TOKEN_REVOKED"):
            auth.identify_user(session, scenario.agent)


def test_revoked_administrator_cannot_finish_an_already_authorized_write(scenario, monkeypatch):
    revoked = scenario.second.user_id
    target = scenario.agent.user_id
    original_lock = users.lock_users
    reaching_lock = Event()

    def watch(session, *ids):
        if target in ids:
            reaching_lock.set()
        return original_lock(session, *ids)

    monkeypatch.setattr(users, "lock_users", watch)

    def pending_update():
        with scenario.database.sessions() as session:
            assert auth.identify_user(session, scenario.second).role == UserRole.ADMIN
            with pytest.raises(AuthenticationError) as err:
                admin.update_profile(
                    session,
                    scenario.settings,
                    scenario.second,
                    target,
                    _patch("blocked@example.com"),
                )
            return err.value.reason

    with ThreadPoolExecutor(max_workers=1) as pool, scenario.database.sessions() as writer:
        lock_domain(writer, ADMINISTRATION_LOCK)
        original_lock(writer, scenario.first.user_id, revoked)
        future = pool.submit(pending_update)
        assert reaching_lock.wait(15)
        admin.change_role(writer, scenario.settings, scenario.first, revoked, UserRole.REQUESTER)
        assert future.result(timeout=15) == AuthFailure.REVOKED_TOKEN
    with scenario.database.sessions() as session:
        assert admin.get_user(session, target).email == "person3@example.com"


def test_real_error_after_flush_rolls_back_creation(scenario, monkeypatch):
    add = users.add_user

    def fail_after_insert(session, **values):
        add(session, **values)
        session.execute(text("SELECT 1 / 0"))

    monkeypatch.setattr(users, "add_user", fail_after_insert)
    with scenario.database.sessions() as session, pytest.raises(DBAPIError):
        admin.create_user(
            session, scenario.settings, scenario.first, _new("rolled-back@example.com")
        )
    with scenario.database.sessions() as session:
        assert users.find_id_by_email(session, "rolled-back@example.com") is None
