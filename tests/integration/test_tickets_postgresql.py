from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import timedelta
from threading import Event
from uuid import uuid4

import pytest
from sqlalchemy import delete, func, select, text
from sqlalchemy.exc import DBAPIError

from app.core.config import Settings
from app.core.security.tokens import AccessTokenClaims
from app.db.locks import ADMINISTRATION_LOCK, SLA_PUBLICATION_LOCK, lock_domain
from app.db.session import Database, DatabaseUnavailableError
from app.domain.auth import AuthenticationError, AuthFailure
from app.domain.categories import CategoryError, CategoryFailure
from app.domain.enums import HistoryEvent, HistoryVisibility, TicketPriority, UserRole
from app.domain.tickets import TicketError, TicketFailure
from app.models import Category, SLAPolicy, Ticket, TicketHistory, TicketSLA, User
from app.repositories import categories as category_rows
from app.repositories import ticket_events, users
from app.schemas.tickets import TicketCreate, TicketFilters, TicketPatch
from app.services import auth, categories, tickets
from app.services import users as administration

pytestmark = pytest.mark.postgres_integration


@dataclass(frozen=True)
class Scenario:
    database: Database
    settings: Settings
    requester: AccessTokenClaims
    admin: AccessTokenClaims
    first: int
    second: int
    applicable_policy: int

    def data(self, *, category=None, title="Rede A%_/B"):
        return TicketCreate(
            title=title,
            description="Equipamento sem acesso à rede.",
            category_id=self.first if category is None else category,
            priority=TicketPriority.HIGH,
        )

    def open(self, *, actor=None, category=None, title="Rede A%_/B"):
        with self.database.sessions() as session:
            return tickets.open_ticket(
                session,
                self.settings,
                actor or self.requester,
                self.data(category=category, title=title),
            )


@pytest.fixture
def scenario(isolated_database):
    target, _ = isolated_database
    target.require_reset_permission()
    database = target.database
    settings = Settings(
        environment="test",
        database_lock_timeout_seconds=15,
        database_write_statement_timeout_seconds=20,
    )
    prefix = f"ticket-{uuid4().hex}"
    emails = [f"{prefix}-{i}@example.com" for i in range(2)]
    try:
        with database.sessions.begin() as session:
            moment = session.scalar(select(func.clock_timestamp()))
            people = [
                User(name=f"Pessoa {i}", email=email, role=role, password_hash="ficticio")
                for i, (email, role) in enumerate(
                    zip(emails, (UserRole.REQUESTER, UserRole.ADMIN), strict=True)
                )
            ]
            first, second = (Category(name=f"{prefix} {i}") for i in range(2))
            session.add_all([*people, first, second])
            session.flush()
            requester, admin = (AccessTokenClaims(p.id, p.token_version, 0, 1) for p in people)
            policies = [
                SLAPolicy(
                    priority=priority,
                    version=version,
                    created_at=when,
                    is_active=active,
                    first_response_minutes=minutes,
                    resolution_minutes=minutes + 33,
                    created_by=admin.user_id,
                )
                for priority, version, when, active, minutes in (
                    (TicketPriority.HIGH, 1, moment - timedelta(days=1), False, 80),
                    (TicketPriority.HIGH, 2, moment - timedelta(days=1), True, 19),
                    (TicketPriority.LOW, 1, moment + timedelta(days=1), True, 1),
                )
            ]
            session.add_all(policies)
            session.flush()
            data = Scenario(
                database, settings, requester, admin, first.id, second.id, policies[1].id
            )
        yield data
    finally:
        with database.sessions.begin() as session:
            owner_ids = select(User.id).where(User.email.in_(emails))
            ticket_ids = select(Ticket.id).where(Ticket.requester_id.in_(owner_ids))
            session.execute(delete(TicketHistory).where(TicketHistory.ticket_id.in_(ticket_ids)))
            session.execute(delete(TicketSLA).where(TicketSLA.ticket_id.in_(ticket_ids)))
            session.execute(delete(Ticket).where(Ticket.requester_id.in_(owner_ids)))
            session.execute(delete(SLAPolicy).where(SLAPolicy.created_by.in_(owner_ids)))
            session.execute(
                delete(Category).where(Category.name.startswith(prefix, autoescape=True))
            )
            session.execute(delete(User).where(User.email.in_(emails)))


def _counts(session):
    return tuple(
        session.scalar(select(func.count()).select_from(model))
        for model in (Ticket, TicketSLA, TicketHistory)
    )


def test_opening_persists_historical_policy_deadlines_and_public_event(scenario):
    item = scenario.open()
    with scenario.database.sessions() as session:
        stored = session.get(Ticket, item.id)
        sla = session.get(TicketSLA, item.id)
        history = session.scalars(
            select(TicketHistory).where(TicketHistory.ticket_id == item.id)
        ).one()
        assert stored.requester_id == scenario.requester.user_id
        assert stored.assigned_agent_id is None and stored.category_id == scenario.first
        assert sla.response_policy_id == sla.resolution_policy_id == scenario.applicable_policy
        assert sla.created_at == stored.created_at == history.created_at == item.created_at
        assert sla.first_response_due_at == item.created_at + timedelta(minutes=19)
        assert sla.resolution_due_at == item.created_at + timedelta(minutes=52)
        assert sla.first_response_at is sla.first_response_met is sla.resolution_met is None
        assert history.event_type == HistoryEvent.TICKET_CREATED
        assert history.visibility == HistoryVisibility.PUBLIC and history.previous_values is None
        assert history.new_values == {
            "status": "OPEN",
            "priority": "HIGH",
            "category_id": scenario.first,
        }


def test_missing_policy_leaves_no_rows(scenario):
    data = scenario.data().model_copy(update={"priority": TicketPriority.CRITICAL})
    with scenario.database.sessions() as session:
        with pytest.raises(DatabaseUnavailableError):
            tickets.open_ticket(session, scenario.settings, scenario.requester, data)
        assert not session.in_transaction()
        assert _counts(session) == (0, 0, 0)


def test_opening_observes_policy_committed_under_exclusive_domain_lock(scenario, monkeypatch):
    original = tickets.lock_domain
    reaching_lock = Event()

    def watch(session, domain, *, shared=False):
        if domain == SLA_PUBLICATION_LOCK and shared:
            reaching_lock.set()
        return original(session, domain, shared=shared)

    monkeypatch.setattr(tickets, "lock_domain", watch)
    with ThreadPoolExecutor(max_workers=1) as pool, scenario.database.sessions() as publisher:
        lock_domain(publisher, SLA_PUBLICATION_LOCK)
        users.get_user(publisher, scenario.admin.user_id, lock=True)
        previous = publisher.get(SLAPolicy, scenario.applicable_policy)
        previous.is_active = False
        publisher.flush()
        latest = publisher.scalar(select(func.max(SLAPolicy.created_at)))
        effective_at = latest + timedelta(microseconds=1)
        policy = SLAPolicy(
            priority=TicketPriority.HIGH,
            version=3,
            created_at=effective_at,
            first_response_minutes=15,
            resolution_minutes=40,
            is_active=True,
            created_by=scenario.admin.user_id,
        )
        publisher.add(policy)
        publisher.flush()
        policy_id = policy.id
        future = pool.submit(scenario.open)
        assert reaching_lock.wait(10)
        publisher.commit()
        item = future.result(timeout=15)

    with scenario.database.sessions() as session:
        assert item.created_at == effective_at
        assert session.get(TicketSLA, item.id).response_policy_id == policy_id


def test_owner_scope_literal_search_and_empty_page_count(scenario):
    item = scenario.open()
    other = scenario.open(actor=scenario.admin, title="Rede AXB")
    with scenario.database.sessions() as session:
        with pytest.raises(TicketError) as err:
            tickets.get_ticket(session, other.id, scenario.requester.user_id, UserRole.REQUESTER)
        assert err.value.reason == TicketFailure.NOT_FOUND
        page = tickets.list_tickets(
            session,
            TicketFilters(
                search="%_/", status="OPEN", category_id=scenario.first, sort_by="priority"
            ),
            scenario.admin.user_id,
            UserRole.ADMIN,
        )
        assert [ticket.id for ticket in page.items] == [item.id]
        page = tickets.list_tickets(
            session,
            TicketFilters(page=2, page_size=1),
            scenario.requester.user_id,
            UserRole.REQUESTER,
        )
        assert page.items == [] and page.pagination.total_items == 1


def test_edit_persists_public_diff_and_keeps_historical_category_on_noop(scenario):
    item = scenario.open()
    with scenario.database.sessions() as session:
        edited = tickets.update_ticket(
            session,
            scenario.settings,
            scenario.requester,
            item.id,
            TicketPatch.model_validate({"category_id": scenario.second, "title": "Outro título"}),
        )
        categories.change_activation(
            session, scenario.settings, scenario.admin, scenario.second, False
        )
        same = tickets.update_ticket(
            session,
            scenario.settings,
            scenario.requester,
            item.id,
            TicketPatch.model_validate({"category_id": scenario.second}),
        )
        assert same == edited
        event = session.scalars(
            select(TicketHistory).where(
                TicketHistory.ticket_id == item.id,
                TicketHistory.event_type == HistoryEvent.TICKET_UPDATED,
            )
        ).one()
        assert event.previous_values == {"category_id": scenario.first, "title": item.title}
        assert event.new_values == {"category_id": scenario.second, "title": "Outro título"}
        assert event.created_at == edited.updated_at
        assert session.get(TicketSLA, item.id).response_policy_id == scenario.applicable_policy


@pytest.mark.parametrize("failure", ["add_initial_sla", "add_history"])
def test_real_opening_error_rolls_back_all_rows(scenario, monkeypatch, failure):
    original = getattr(ticket_events, failure)

    def fail(session, *args, **kwargs):
        original(session, *args, **kwargs)
        session.flush()
        session.execute(text("SELECT 1 / 0"))

    monkeypatch.setattr(ticket_events, failure, fail)
    with pytest.raises(DBAPIError):
        scenario.open()
    with scenario.database.sessions() as session:
        assert _counts(session) == (0, 0, 0)


def test_real_edit_failure_rolls_back_ticket_and_history(scenario, monkeypatch):
    item = scenario.open()
    original = ticket_events.add_history

    def fail(session, **kwargs):
        original(session, **kwargs)
        session.flush()
        session.execute(text("SELECT 1 / 0"))

    monkeypatch.setattr(ticket_events, "add_history", fail)
    with scenario.database.sessions() as session, pytest.raises(DBAPIError):
        tickets.update_ticket(
            session,
            scenario.settings,
            scenario.requester,
            item.id,
            TicketPatch.model_validate({"title": "Este título será revertido"}),
        )
    with scenario.database.sessions() as session:
        assert session.get(Ticket, item.id).title == item.title
        assert _counts(session) == (1, 1, 1)


@pytest.mark.parametrize("operation", ["open", "reclassify"])
@pytest.mark.parametrize("winner", ["ticket", "deactivation"])
def test_ticket_write_and_deactivation_obey_category_lock(scenario, monkeypatch, operation, winner):
    existing = scenario.open(category=scenario.second) if operation == "reclassify" else None
    original = category_rows.lock_category
    reaching_lock = Event()

    def ticket_write(session):
        if existing is None:
            return tickets.open_ticket(
                session, scenario.settings, scenario.requester, scenario.data()
            )
        return tickets.update_ticket(
            session,
            scenario.settings,
            scenario.requester,
            existing.id,
            TicketPatch.model_validate({"category_id": scenario.first}),
        )

    def deactivate(session):
        categories.change_activation(
            session, scenario.settings, scenario.admin, scenario.first, False
        )

    def run(action):
        with scenario.database.sessions() as session:
            try:
                return action(session)
            except CategoryError as exc:
                assert not session.in_transaction()
                return exc.reason

    with ThreadPoolExecutor(max_workers=1) as pool, scenario.database.sessions() as holder:
        if winner == "ticket" and operation == "open":
            lock_domain(holder, SLA_PUBLICATION_LOCK, shared=True)
        claims = scenario.requester if winner == "ticket" else scenario.admin
        users.get_user(holder, claims.user_id, lock=True)
        original(holder, scenario.first)

        def watch(session, category_id):
            if session is not holder:
                reaching_lock.set()
            return original(session, category_id)

        monkeypatch.setattr(category_rows, "lock_category", watch)
        future = pool.submit(run, deactivate if winner == "ticket" else ticket_write)
        assert reaching_lock.wait(10)
        if winner == "ticket":
            accepted = ticket_write(holder)
            future.result(timeout=15)
        else:
            deactivate(holder)
            assert future.result(timeout=15) == CategoryFailure.INACTIVE

    with scenario.database.sessions() as session:
        assert session.get(Category, scenario.first).is_active is False
        if winner == "ticket":
            assert session.get(Ticket, accepted.id).category_id == scenario.first
            assert _counts(session) == ((1, 1, 1) if existing is None else (1, 1, 2))
        elif existing is None:
            assert _counts(session) == (0, 0, 0)
        else:
            assert session.get(Ticket, existing.id).category_id == scenario.second
            assert _counts(session) == (1, 1, 1)


@pytest.mark.parametrize("operation", ["open", "edit"])
def test_actor_revocation_is_seen_under_lock(scenario, monkeypatch, operation):
    existing = scenario.open() if operation == "edit" else None
    original = users.get_user
    reaching_lock = Event()

    def watch(session, actor_id, *, lock=False):
        if lock and actor_id == scenario.requester.user_id:
            reaching_lock.set()
        return original(session, actor_id, lock=lock)

    def pending():
        with scenario.database.sessions() as session:
            assert auth.identify_user(session, scenario.requester).is_active is True
            with pytest.raises(AuthenticationError) as err:
                if existing is None:
                    tickets.open_ticket(
                        session, scenario.settings, scenario.requester, scenario.data()
                    )
                else:
                    tickets.update_ticket(
                        session,
                        scenario.settings,
                        scenario.requester,
                        existing.id,
                        TicketPatch.model_validate({"title": "Tentativa revogada"}),
                    )
            assert not session.in_transaction()
            return err.value.reason

    monkeypatch.setattr(users, "get_user", watch)
    with ThreadPoolExecutor(max_workers=1) as pool, scenario.database.sessions() as holder:
        lock_domain(holder, ADMINISTRATION_LOCK)
        users.lock_users(holder, scenario.admin.user_id, scenario.requester.user_id)
        future = pool.submit(pending)
        assert reaching_lock.wait(10)
        administration.change_activation(
            holder, scenario.settings, scenario.admin, scenario.requester.user_id, False
        )
        assert future.result(timeout=15) == AuthFailure.REVOKED_TOKEN
    with scenario.database.sessions() as session:
        assert _counts(session) == ((0, 0, 0) if existing is None else (1, 1, 1))
