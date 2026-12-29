from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from threading import Barrier, Event
from uuid import uuid4

import pytest
from sqlalchemy import delete, select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from app.core.config import Settings
from app.core.security.tokens import AccessTokenClaims
from app.db.base import normalized_category
from app.db.locks import ADMINISTRATION_LOCK, lock_domain
from app.db.session import Database
from app.domain.auth import AuthenticationError, AuthFailure
from app.domain.categories import CategoryError, CategoryFailure
from app.domain.enums import TicketPriority, UserRole
from app.models import Category, Ticket, User
from app.repositories import categories as records
from app.repositories import users
from app.schemas.categories import CategoryCreate, CategoryFilters, CategoryPatch, CategoryResponse
from app.services import auth, categories
from app.services import users as administration

pytestmark = pytest.mark.postgres_integration


@dataclass(frozen=True)
class Scenario:
    database: Database
    settings: Settings
    first: AccessTokenClaims
    second: AccessTokenClaims
    prefix: str

    def name(self, suffix: str) -> str:
        return f"{self.prefix} {suffix}"

    def create(self, suffix: str) -> CategoryResponse:
        with self.database.sessions() as session:
            return categories.create_category(
                session, self.settings, self.first, CategoryCreate(name=self.name(suffix))
            )


@pytest.fixture
def scenario(isolated_database):
    target, _ = isolated_database
    target.require_reset_permission()
    database = target.database
    prefix = f"cat-{uuid4().hex}"
    emails = [f"{prefix}-{number}@example.com" for number in (1, 2)]
    settings = Settings(
        environment="test",
        database_lock_timeout_seconds=15,
        database_write_statement_timeout_seconds=20,
    )
    try:
        with database.sessions.begin() as session:
            admins = [
                User(
                    name="Admin de teste",
                    email=email,
                    role=UserRole.ADMIN,
                    password_hash="ficticio",
                )
                for email in emails
            ]
            session.add_all(admins)
            session.flush()
            first, second = (AccessTokenClaims(row.id, row.token_version, 0, 1) for row in admins)
        yield Scenario(database, settings, first, second, prefix)
    finally:
        with database.sessions.begin() as session:
            owner_ids = select(User.id).where(User.email.in_(emails))
            session.execute(delete(Ticket).where(Ticket.requester_id.in_(owner_ids)))
            session.execute(delete(Category).where(Category.name.contains(prefix, autoescape=True)))
            session.execute(delete(User).where(User.email.in_(emails)))


def test_persists_literal_display_and_applies_functional_unicode_uniqueness(scenario):
    name = "\u3000" + scenario.name("Café İ") + "\u0085"
    equivalent = "\u2007" + scenario.name("CAFE\u0301 i\u0307") + "\u00a0"
    with scenario.database.sessions() as session:
        created = categories.create_category(
            session, scenario.settings, scenario.first, CategoryCreate(name=name, description="")
        )
    with scenario.database.sessions() as session:
        result = session.scalar(
            select(Category).where(
                normalized_category(Category.name) == normalized_category(equivalent)
            )
        )
        assert result is not None
        assert result.id == created.id
        assert result.name == name
        assert result.description == ""
        assert result.is_active is True
        assert result.deactivated_at is None
        with pytest.raises(CategoryError) as err:
            categories.create_category(
                session, scenario.settings, scenario.second, CategoryCreate(name=equivalent)
            )
        assert err.value.reason == CategoryFailure.DUPLICATE_NAME
        assert not session.in_transaction()


def _race(database: Database, *actions: Callable[[Session], CategoryResponse]):
    start = Barrier(len(actions), timeout=15)

    def run(action):
        with database.sessions() as session:
            start.wait()
            try:
                return action(session)
            except CategoryError as exc:
                assert not session.in_transaction()
                return exc.reason

    with ThreadPoolExecutor(max_workers=len(actions)) as pool:
        return list(pool.map(run, actions))


@pytest.mark.parametrize("case", ["create-create", "edit-edit", "create-edit"])
def test_concurrent_equivalent_names_have_exactly_one_winner(scenario, case):
    first_target = scenario.create("Origem A") if case == "edit-edit" else None
    second_target = scenario.create("Origem B") if case != "create-create" else None
    first_name = scenario.name("Rede")
    second_name = "\u00a0" + scenario.name("REDE") + "\u3000"

    def change(session, actor, target, name):
        if target is None:
            return categories.create_category(
                session, scenario.settings, actor, CategoryCreate(name=name)
            )
        return categories.update_category(
            session,
            scenario.settings,
            actor,
            target.id,
            CategoryPatch.model_validate({"name": name}),
        )

    results = _race(
        scenario.database,
        lambda session: change(session, scenario.first, first_target, first_name),
        lambda session: change(session, scenario.second, second_target, second_name),
    )
    winners = [result for result in results if isinstance(result, CategoryResponse)]
    assert len(winners) == 1
    assert results.count(CategoryFailure.DUPLICATE_NAME) == 1
    with scenario.database.sessions() as session:
        winner = session.scalar(
            select(Category).where(
                normalized_category(Category.name) == normalized_category(first_name)
            )
        )
        assert winner is not None
        assert winner.id == winners[0].id
        assert winner.name in {first_name, second_name}
        for target in (first_target, second_target):
            if target is not None and target.id != winner.id:
                assert session.get(Category, target.id).name == target.name


def test_locked_actor_revalidation_observes_concurrent_revocation(scenario, monkeypatch):
    category = scenario.create("Antes")
    original_lock = users.lock_users
    reaching_lock = Event()

    def watch(session, *ids):
        if ids == (scenario.second.user_id,):
            reaching_lock.set()
        return original_lock(session, *ids)

    monkeypatch.setattr(users, "lock_users", watch)

    def pending_update():
        with scenario.database.sessions() as session:
            assert auth.identify_user(session, scenario.second).role == UserRole.ADMIN
            with pytest.raises(AuthenticationError) as err:
                categories.update_category(
                    session,
                    scenario.settings,
                    scenario.second,
                    category.id,
                    CategoryPatch.model_validate({"name": scenario.name("Indevida")}),
                )
            return err.value.reason

    with ThreadPoolExecutor(max_workers=1) as pool, scenario.database.sessions() as writer:
        lock_domain(writer, ADMINISTRATION_LOCK)
        original_lock(writer, scenario.first.user_id, scenario.second.user_id)
        future = pool.submit(pending_update)
        assert reaching_lock.wait(15)
        administration.change_role(
            writer, scenario.settings, scenario.first, scenario.second.user_id, UserRole.AGENT
        )
        assert future.result(timeout=15) == AuthFailure.REVOKED_TOKEN
    with scenario.database.sessions() as session:
        assert categories.get_category(session, category.id, UserRole.ADMIN).name == category.name


def test_activation_and_reactivation_preserve_the_existing_ticket_reference(scenario):
    category = scenario.create("Em uso")
    with scenario.database.sessions.begin() as session:
        ticket = Ticket(
            title="Chamado sintético",
            description="Vínculo anterior à desativação",
            requester_id=scenario.second.user_id,
            category_id=category.id,
            priority=TicketPriority.MEDIUM,
        )
        session.add(ticket)
        session.flush()
        ticket_id = ticket.id
    with scenario.database.sessions() as session:
        stopped = categories.change_activation(
            session, scenario.settings, scenario.first, category.id, False
        )
        repeated = categories.change_activation(
            session, scenario.settings, scenario.first, category.id, False
        )
        assert stopped == repeated
        row = session.get(Category, category.id)
        assert row is not None
        assert row.deactivated_at == stopped.updated_at
        assert session.get(Ticket, ticket_id).category_id == category.id
        with pytest.raises(CategoryError) as err:
            categories.get_category(session, category.id, UserRole.REQUESTER)
        assert err.value.reason == CategoryFailure.NOT_FOUND
        reactivated = categories.change_activation(
            session, scenario.settings, scenario.first, category.id, True
        )
        assert reactivated.is_active is True
        assert session.get(Category, category.id).deactivated_at is None
        assert session.get(Ticket, ticket_id).category_id == category.id


def test_postgresql_list_preserves_visibility_total_and_order_on_an_empty_page(scenario):
    first = scenario.create("BBB")
    second = scenario.create("AAA")
    with scenario.database.sessions() as session:
        categories.change_activation(session, scenario.settings, scenario.first, second.id, False)
        page = categories.list_categories(
            session, CategoryFilters(sort_by="name", sort_order="asc"), UserRole.ADMIN
        )
        assert [category.id for category in page.items] == [second.id, first.id]
        page = categories.list_categories(
            session, CategoryFilters(page=2, page_size=1), UserRole.AGENT
        )
        assert page.items == []
        assert page.pagination.total_items == 1
        page = categories.list_categories(
            session, CategoryFilters(is_active=False), UserRole.REQUESTER
        )
        assert page.items == []
        assert page.pagination.total_items == 0


def test_real_error_after_update_rolls_back_activation(scenario, monkeypatch):
    category = scenario.create("Rollback")
    change = records.change_activation

    def fail_after_update(session, category_id, *, is_active):
        change(session, category_id, is_active=is_active)
        session.execute(text("SELECT 1 / 0"))

    monkeypatch.setattr(records, "change_activation", fail_after_update)
    with scenario.database.sessions() as session, pytest.raises(DBAPIError):
        categories.change_activation(session, scenario.settings, scenario.first, category.id, False)
    with scenario.database.sessions() as session:
        persisted = session.get(Category, category.id)
        assert persisted.is_active is True
        assert persisted.deactivated_at is None
        assert persisted.updated_at == category.updated_at
