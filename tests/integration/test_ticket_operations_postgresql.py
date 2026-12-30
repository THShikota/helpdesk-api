from base64 import urlsafe_b64encode
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import timedelta
from threading import Barrier, Event
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import delete, select, text
from sqlalchemy.exc import DBAPIError

from app.core.config import Settings
from app.core.security.tokens import AccessTokenClaims, AccessTokens
from app.db.locks import ADMINISTRATION_LOCK, SLA_PUBLICATION_LOCK, lock_domain
from app.db.session import Database, DatabaseUnavailableError
from app.domain.auth import AuthenticationError, AuthFailure
from app.domain.enums import HistoryEvent, HistoryVisibility, TicketPriority, TicketStatus, UserRole
from app.domain.tickets import TicketError, TicketFailure
from app.domain.users import UserFailure, UserManagementError
from app.main import create_app
from app.models import (
    Category,
    SLAPolicy,
    Ticket,
    TicketHistory,
    TicketInteraction,
    TicketSLA,
    User,
)
from app.repositories import ticket_events, tickets, users
from app.schemas.tickets import ReassignAgent, TicketCreate, TicketTransition
from app.services import auth, ticket_operations, ticket_transitions
from app.services import tickets as ticket_service
from app.services import users as administration

pytestmark = pytest.mark.postgres_integration
REASON = "Redistribuição da fila de suporte."


@dataclass(frozen=True)
class Scenario:
    database: Database
    settings: Settings
    first_admin: AccessTokenClaims
    second_admin: AccessTokenClaims
    first_agent: AccessTokenClaims
    second_agent: AccessTokenClaims
    third_agent: AccessTokenClaims
    ticket_id: int
    policies: dict

    def assign(self, session, actor, agent=None):
        return ticket_operations.assign_ticket(session, self.settings, actor, self.ticket_id, agent)

    def reassign(self, session, actor, agent):
        return ticket_operations.reassign_ticket(
            session,
            self.settings,
            actor,
            self.ticket_id,
            ReassignAgent(agent_id=agent, reason=REASON),
        )

    def priority(self, session, actor, value):
        return ticket_operations.change_priority(
            session, self.settings, actor, self.ticket_id, value
        )


@pytest.fixture
def scenario(isolated_database):
    target, _ = isolated_database
    target.require_reset_permission()
    database = target.database
    prefix = f"assignment-{uuid4().hex}"
    roles = (
        UserRole.ADMIN,
        UserRole.ADMIN,
        UserRole.AGENT,
        UserRole.AGENT,
        UserRole.AGENT,
        UserRole.REQUESTER,
    )
    emails = [f"{prefix}-{i}@example.com" for i in range(len(roles))]
    settings = Settings(
        environment="test",
        database_lock_timeout_seconds=15,
        database_write_statement_timeout_seconds=20,
    )
    try:
        with database.sessions.begin() as session:
            people = [
                User(name=f"Pessoa {i}", email=email, role=role, password_hash="ficticio")
                for i, (email, role) in enumerate(zip(emails, roles, strict=True))
            ]
            category = Category(name=prefix)
            session.add_all([*people, category])
            session.flush()
            start = ticket_events.operation_time(session) - timedelta(days=1)
            policies = {}
            for key, minutes in (
                (TicketPriority.MEDIUM, 40),
                (TicketPriority.LOW, 80),
                (TicketPriority.HIGH, 20),
                (TicketPriority.CRITICAL, 10),
            ):
                policy = SLAPolicy(
                    priority=key,
                    version=1,
                    created_at=start,
                    first_response_minutes=minutes,
                    resolution_minutes=minutes * 2,
                    created_by=people[0].id,
                )
                session.add(policy)
                session.flush()
                policies[key] = policy.id
            claims = [AccessTokenClaims(row.id, row.token_version, 0, 1) for row in people]
            category_id = category.id
        with database.sessions() as session:
            ticket = ticket_service.open_ticket(
                session,
                settings,
                claims[-1],
                TicketCreate(
                    title="Conexão indisponível",
                    description="Rede sem acesso",
                    category_id=category_id,
                    priority=TicketPriority.MEDIUM,
                ),
            )
        yield Scenario(database, settings, *claims[:-1], ticket.id, policies)
    finally:
        with database.sessions.begin() as session:
            owner_ids = select(User.id).where(User.email.in_(emails))
            ticket_ids = select(Ticket.id).where(Ticket.requester_id.in_(owner_ids))
            session.execute(
                delete(TicketInteraction).where(TicketInteraction.ticket_id.in_(ticket_ids))
            )
            session.execute(delete(TicketHistory).where(TicketHistory.ticket_id.in_(ticket_ids)))
            session.execute(delete(TicketSLA).where(TicketSLA.ticket_id.in_(ticket_ids)))
            session.execute(delete(Ticket).where(Ticket.requester_id.in_(owner_ids)))
            session.execute(delete(SLAPolicy).where(SLAPolicy.created_by.in_(owner_ids)))
            session.execute(delete(Category).where(Category.name == prefix))
            session.execute(delete(User).where(User.email.in_(emails)))


def _events(session, scenario, event):
    return list(
        session.scalars(
            select(TicketHistory)
            .where(TicketHistory.ticket_id == scenario.ticket_id, TicketHistory.event_type == event)
            .order_by(TicketHistory.id)
        )
    )


def _run(scenario, action):
    with scenario.database.sessions() as session:
        try:
            return action(session)
        except (TicketError, UserManagementError, AuthenticationError) as exc:
            assert not session.in_transaction()
            return exc.reason
        except DatabaseUnavailableError:
            assert not session.in_transaction()
            return "transient"


def _race(scenario, *actions):
    start = Barrier(len(actions), timeout=10)

    def enter(action):
        start.wait()
        return _run(scenario, action)

    with ThreadPoolExecutor(max_workers=len(actions)) as pool:
        return list(pool.map(enter, actions))


def test_assignment_and_reassignment_persist_one_event_each_without_sla_changes(scenario):
    with scenario.database.sessions() as session:
        first = scenario.assign(session, scenario.first_agent)
        second = scenario.reassign(session, scenario.first_admin, scenario.second_agent.user_id)
        ticket = session.get(Ticket, scenario.ticket_id)
        sla = session.get(TicketSLA, scenario.ticket_id)
        (assigned,) = _events(session, scenario, HistoryEvent.TICKET_ASSIGNED)
        (reassigned,) = _events(session, scenario, HistoryEvent.TICKET_REASSIGNED)
        assert first.assigned_agent.id == scenario.first_agent.user_id
        assert second.assigned_agent.id == scenario.second_agent.user_id
        assert ticket.status is TicketStatus.OPEN and ticket.assigned_at == reassigned.created_at
        assert sla.first_response_at is None and sla.updated_at == sla.created_at
        assert assigned.previous_values == {"assigned_agent_id": None}
        assert assigned.new_values == reassigned.previous_values
        assert reassigned.new_values == {"assigned_agent_id": scenario.second_agent.user_id}
        assert reassigned.visibility == HistoryVisibility.PUBLIC and reassigned.reason == REASON
        assert REASON not in second.model_dump_json()


@pytest.mark.parametrize("roles", ["agent-agent", "agent-admin", "admin-admin"])
def test_disputed_assignment_creates_a_single_winner_and_event(scenario, roles):
    left, right = roles.split("-")

    def first(session):
        if left == "admin":
            return scenario.assign(session, scenario.first_admin, scenario.first_agent.user_id)
        return scenario.assign(session, scenario.first_agent)

    def second(session):
        if right == "admin":
            return scenario.assign(session, scenario.second_admin, scenario.second_agent.user_id)
        return scenario.assign(session, scenario.second_agent)

    results = _race(scenario, first, second)
    assert results.count(TicketFailure.ALREADY_ASSIGNED) == 1
    winner = next(row for row in results if row != TicketFailure.ALREADY_ASSIGNED)
    with scenario.database.sessions() as session:
        (event,) = _events(session, scenario, HistoryEvent.TICKET_ASSIGNED)
        stored = session.get(Ticket, scenario.ticket_id)
        assert event.new_values == {"assigned_agent_id": stored.assigned_agent_id}
        assert stored.assigned_agent_id == winner.assigned_agent.id


@pytest.mark.parametrize(
    ("operation", "mutation"),
    [
        ("assign", "activation"),
        ("assign", "role"),
        ("reassign", "activation"),
    ],
)
@pytest.mark.parametrize("winner", ["ticket", "user"])
def test_assignment_serializes_with_agent_eligibility(
    scenario, monkeypatch, operation, mutation, winner
):
    agent = scenario.second_agent.user_id
    previous = scenario.first_agent.user_id
    if operation == "reassign":
        with scenario.database.sessions() as session:
            scenario.assign(session, scenario.first_agent)
    original = users.lock_users
    reaching_lock = Event()

    def ticket_write(session):
        if operation == "reassign":
            return scenario.reassign(session, scenario.first_admin, agent)
        return scenario.assign(session, scenario.first_admin, agent)

    def user_write(session):
        if mutation == "role":
            return administration.change_role(
                session, scenario.settings, scenario.second_admin, agent, UserRole.REQUESTER
            )
        return administration.change_activation(
            session, scenario.settings, scenario.second_admin, agent, False
        )

    with ThreadPoolExecutor(max_workers=1) as pool, scenario.database.sessions() as holder:
        if winner == "user":
            lock_domain(holder, ADMINISTRATION_LOCK)
            original(holder, scenario.second_admin.user_id, agent)
        else:
            ids = (scenario.first_admin.user_id, agent)
            original(holder, *ids, *((previous,) if operation == "reassign" else ()))

        def watch(session, *ids):
            if session is not holder and agent in ids:
                reaching_lock.set()
            return original(session, *ids)

        monkeypatch.setattr(users, "lock_users", watch)
        pending = pool.submit(_run, scenario, user_write if winner == "ticket" else ticket_write)
        assert reaching_lock.wait(10)
        if winner == "ticket":
            assert ticket_write(holder).assigned_agent.id == agent
            assert pending.result(timeout=15) == UserFailure.HAS_ACTIVE_TICKETS
        else:
            user_write(holder)
            assert pending.result(timeout=15) == TicketFailure.AGENT_UNAVAILABLE

    with scenario.database.sessions() as session:
        stored = session.get(Ticket, scenario.ticket_id)
        target = session.get(User, agent)
        if winner == "ticket":
            assert (
                stored.assigned_agent_id == agent
                and target.is_active
                and target.role == UserRole.AGENT
            )
        else:
            assert stored.assigned_agent_id == (previous if operation == "reassign" else None)
            assert not target.is_active or target.role != UserRole.AGENT
        event = (
            HistoryEvent.TICKET_REASSIGNED
            if operation == "reassign"
            else HistoryEvent.TICKET_ASSIGNED
        )
        assert len(_events(session, scenario, event)) == (winner == "ticket")


def test_concurrent_reassignments_with_stale_predecessor_do_not_duplicate_history(
    scenario, monkeypatch
):
    with scenario.database.sessions() as session:
        scenario.assign(session, scenario.first_agent)
    original = tickets.get_edit_target
    read = Barrier(2, timeout=10)

    def watch(*args, lock):
        ticket = original(*args, lock=lock)
        if not lock:
            read.wait()
        return ticket

    monkeypatch.setattr(tickets, "get_edit_target", watch)
    results = _race(
        scenario,
        lambda s: scenario.reassign(s, scenario.first_admin, scenario.second_agent.user_id),
        lambda s: scenario.reassign(s, scenario.second_admin, scenario.third_agent.user_id),
    )
    assert results.count("transient") == 1
    with scenario.database.sessions() as session:
        (event,) = _events(session, scenario, HistoryEvent.TICKET_REASSIGNED)
        assert event.previous_values == {"assigned_agent_id": scenario.first_agent.user_id}
        assert event.new_values == {
            "assigned_agent_id": session.get(Ticket, scenario.ticket_id).assigned_agent_id
        }


@pytest.mark.parametrize("endpoint", ["reassign", "transitions"])
def test_http_503_when_concurrent_reassignment_changes_locked_agent_set(
    scenario, monkeypatch, endpoint
):
    ticket_id = scenario.ticket_id
    incumbent = scenario.first_agent.user_id
    winning_agent = scenario.second_agent.user_id
    losing_actor = scenario.second_admin
    with scenario.database.sessions() as session:
        scenario.assign(session, scenario.first_agent)
        if endpoint == "transitions":
            ticket_transitions.transition_ticket(
                session,
                scenario.settings,
                scenario.first_agent,
                ticket_id,
                TicketTransition.model_validate({"target_status": "IN_PROGRESS"}),
            )
        ticket = session.get(Ticket, ticket_id)
        retained_ticket = {
            column.key: getattr(ticket, column.key)
            for column in Ticket.__table__.columns
            if column.key not in {"assigned_agent_id", "assigned_at", "updated_at"}
        }
        sla = session.get(TicketSLA, ticket_id)
        retained_sla = {
            column.key: getattr(sla, column.key) for column in TicketSLA.__table__.columns
        }
        history_before = list(
            session.scalars(
                select(TicketHistory.id)
                .where(TicketHistory.ticket_id == ticket_id)
                .order_by(TicketHistory.id)
            )
        )

    settings = Settings(
        environment="test",
        database_url=None,
        jwt_secret=SecretStr(urlsafe_b64encode(bytes(range(32))).decode().rstrip("=")),
        jwt_issuer="https://issuer.example.invalid",
        jwt_audience="helpdesk-ticket-concurrency",
        account_hmac_key=None,
        account_hmac_previous_key=None,
        database_lock_timeout_seconds=scenario.settings.database_lock_timeout_seconds,
        database_write_statement_timeout_seconds=scenario.settings.database_write_statement_timeout_seconds,
    )
    app = create_app(settings)
    app.state.database = scenario.database
    token = AccessTokens(settings).issue(losing_actor.user_id, losing_actor.token_version)
    data = (
        {"agent_id": scenario.third_agent.user_id, "reason": REASON}
        if endpoint == "reassign"
        else {"target_status": "RESOLVED", "resolution_description": "Restabelecimento confirmado."}
    )
    losing_reached_lock = Event()
    original_lock = users.lock_users

    def watch(session, *ids):
        if losing_actor.user_id in ids:
            assert incumbent in ids and winning_agent not in ids
            losing_reached_lock.set()
        return original_lock(session, *ids)

    with (
        TestClient(app) as client,
        ThreadPoolExecutor(max_workers=1) as pool,
        scenario.database.sessions() as holder,
    ):
        original_lock(
            holder, scenario.first_admin.user_id, losing_actor.user_id, incumbent, winning_agent
        )
        monkeypatch.setattr(users, "lock_users", watch)
        pending = pool.submit(
            client.post,
            f"/api/v1/tickets/{ticket_id}/{endpoint}",
            json=data,
            headers={"Authorization": f"Bearer {token}"},
        )
        assert losing_reached_lock.wait(10)
        winner = scenario.reassign(holder, scenario.first_admin, winning_agent)
        response = pending.result(timeout=15)

    assert response.status_code == 503
    assert response.json() == {
        "error": {
            "code": "SERVICE_UNAVAILABLE",
            "message": "Serviço temporariamente indisponível.",
            "request_id": response.headers["X-Request-ID"],
        }
    }
    with scenario.database.sessions() as session:
        ticket = session.get(Ticket, ticket_id)
        assert ticket.assigned_agent_id == winning_agent == winner.assigned_agent.id
        assert ticket.assigned_at == ticket.updated_at == winner.updated_at
        assert {key: getattr(ticket, key) for key in retained_ticket} == retained_ticket
        sla = session.get(TicketSLA, ticket_id)
        assert {key: getattr(sla, key) for key in retained_sla} == retained_sla
        history = list(
            session.scalars(
                select(TicketHistory)
                .where(TicketHistory.ticket_id == ticket_id)
                .order_by(TicketHistory.id)
            )
        )
        assert [row.id for row in history[:-1]] == history_before
        winning_event = history[-1]
        assert winning_event.id not in history_before
        assert winning_event.event_type == HistoryEvent.TICKET_REASSIGNED
        assert winning_event.actor_id == scenario.first_admin.user_id
        assert winning_event.previous_values == {"assigned_agent_id": incumbent}
        assert winning_event.new_values == {"assigned_agent_id": winning_agent}
        assert winning_event.created_at == winner.updated_at
        assert (
            session.scalar(
                select(TicketInteraction.id).where(TicketInteraction.ticket_id == ticket_id)
            )
            is None
        )


def test_reassignment_and_admin_priority_preserve_both_effects(scenario):
    with scenario.database.sessions() as session:
        scenario.assign(session, scenario.first_agent)
    _race(
        scenario,
        lambda s: scenario.reassign(s, scenario.first_admin, scenario.second_agent.user_id),
        lambda s: scenario.priority(s, scenario.second_admin, TicketPriority.LOW),
    )
    with scenario.database.sessions() as session:
        stored = session.get(Ticket, scenario.ticket_id)
        assert (
            stored.priority == TicketPriority.LOW
            and stored.assigned_agent_id == scenario.second_agent.user_id
        )
        assert len(_events(session, scenario, HistoryEvent.TICKET_REASSIGNED)) == 1
        assert len(_events(session, scenario, HistoryEvent.PRIORITY_CHANGED)) == 1


def test_priority_rechecks_responsibility_after_concurrent_reassignment(scenario, monkeypatch):
    agent = scenario.first_agent
    original = users.get_user
    reached = Event()

    def watch(session, user_id, *, lock=False):
        if user_id == agent.user_id and lock:
            reached.set()
        return original(session, user_id, lock=lock)

    def pending(session):
        assert (
            ticket_service.get_ticket(
                session, scenario.ticket_id, agent.user_id, UserRole.AGENT
            ).assigned_agent.id
            == agent.user_id
        )
        return scenario.priority(session, agent, TicketPriority.CRITICAL)

    with scenario.database.sessions() as session:
        scenario.assign(session, agent)
    monkeypatch.setattr(users, "get_user", watch)
    with ThreadPoolExecutor(max_workers=1) as pool, scenario.database.sessions() as holder:
        users.lock_users(
            holder, scenario.first_admin.user_id, agent.user_id, scenario.second_agent.user_id
        )
        losing = pool.submit(_run, scenario, pending)
        assert reached.wait(10)
        scenario.reassign(holder, scenario.first_admin, scenario.second_agent.user_id)
        assert losing.result(timeout=15) == TicketFailure.FORBIDDEN
    with scenario.database.sessions() as session:
        assert _events(session, scenario, HistoryEvent.PRIORITY_CHANGED) == []


@pytest.mark.parametrize("identical", [False, True])
def test_concurrent_priority_changes_record_only_effective_states(scenario, identical):
    second = TicketPriority.CRITICAL if identical else TicketPriority.HIGH
    _race(
        scenario,
        lambda s: scenario.priority(s, scenario.first_admin, TicketPriority.CRITICAL),
        lambda s: scenario.priority(s, scenario.second_admin, second),
    )
    with scenario.database.sessions() as session:
        events = _events(session, scenario, HistoryEvent.PRIORITY_CHANGED)
        assert len(events) == (1 if identical else 2)
        assert events[0].previous_values == {"priority": "MEDIUM"}
        if not identical:
            assert events[1].previous_values == events[0].new_values
        latest = session.get(Ticket, scenario.ticket_id).priority
        assert events[-1].new_values == {"priority": latest}
        assert (
            session.get(TicketSLA, scenario.ticket_id).resolution_policy_id
            == scenario.policies[latest]
        )


def test_priority_rejects_concurrently_revoked_executor(scenario, monkeypatch):
    actor = scenario.first_admin
    original = users.get_user
    reached = Event()

    def watch(session, user_id, *, lock=False):
        if user_id == actor.user_id and lock:
            reached.set()
        return original(session, user_id, lock=lock)

    def pending(session):
        assert auth.identify_user(session, actor).role == UserRole.ADMIN
        return scenario.priority(session, actor, TicketPriority.CRITICAL)

    monkeypatch.setattr(users, "get_user", watch)
    with ThreadPoolExecutor(max_workers=1) as pool, scenario.database.sessions() as holder:
        lock_domain(holder, ADMINISTRATION_LOCK)
        users.lock_users(holder, actor.user_id, scenario.second_admin.user_id)
        losing = pool.submit(_run, scenario, pending)
        assert reached.wait(10)
        administration.change_role(
            holder, scenario.settings, scenario.second_admin, actor.user_id, UserRole.REQUESTER
        )
        assert losing.result(timeout=15) == AuthFailure.REVOKED_TOKEN
    with scenario.database.sessions() as session:
        assert _events(session, scenario, HistoryEvent.PRIORITY_CHANGED) == []


def test_priority_after_publication_uses_original_opening_and_keeps_late_response(
    scenario, monkeypatch
):
    shared_requested = Event()
    original = ticket_operations.lock_domain
    with ThreadPoolExecutor(max_workers=1) as pool, scenario.database.sessions() as publisher:
        lock_domain(publisher, SLA_PUBLICATION_LOCK)
        users.get_user(publisher, scenario.first_admin.user_id, lock=True)
        ticket = publisher.get(Ticket, scenario.ticket_id)
        opening = ticket.created_at
        sla = publisher.get(TicketSLA, scenario.ticket_id)
        first_due = sla.first_response_due_at
        finished = first_due + timedelta(seconds=1)
        sla.first_response_at, sla.first_response_met = finished, False
        previous = publisher.get(SLAPolicy, scenario.policies[TicketPriority.CRITICAL])
        previous.is_active = False
        publisher.flush()
        publisher.add(
            SLAPolicy(
                priority=TicketPriority.CRITICAL,
                version=2,
                created_at=opening + timedelta(microseconds=1),
                first_response_minutes=3,
                resolution_minutes=6,
                created_by=scenario.first_admin.user_id,
            )
        )

        def watch(session, key, *, shared=False):
            if shared and key == SLA_PUBLICATION_LOCK:
                shared_requested.set()
            return original(session, key, shared=shared)

        monkeypatch.setattr(ticket_operations, "lock_domain", watch)
        change = pool.submit(
            _run,
            scenario,
            lambda s: scenario.priority(s, scenario.second_admin, TicketPriority.CRITICAL),
        )
        assert shared_requested.wait(10)
        publisher.commit()
        assert change.result(timeout=15).priority == TicketPriority.CRITICAL
    with scenario.database.sessions() as session:
        sla = session.get(TicketSLA, scenario.ticket_id)
        assert sla.first_response_at == finished and sla.first_response_met is False
        assert (
            sla.first_response_due_at == first_due
            and sla.response_policy_id == scenario.policies[TicketPriority.MEDIUM]
        )
        assert sla.resolution_policy_id == scenario.policies[TicketPriority.CRITICAL]
        assert sla.resolution_due_at == opening + timedelta(minutes=20)


@pytest.mark.parametrize(
    ("action", "event"),
    [
        ("assign", HistoryEvent.TICKET_ASSIGNED),
        ("reassign", HistoryEvent.TICKET_REASSIGNED),
        ("priority", HistoryEvent.PRIORITY_CHANGED),
    ],
)
def test_failure_after_flush_rolls_back_assignment_priority_sla_and_history(
    scenario, monkeypatch, action, event
):
    with scenario.database.sessions() as session:
        if action == "reassign":
            scenario.assign(session, scenario.first_agent)
        before = session.get(Ticket, scenario.ticket_id)
        original_fields = (
            before.assigned_agent_id,
            before.priority,
            before.assigned_at,
            before.updated_at,
        )
        before_sla = session.get(TicketSLA, scenario.ticket_id)
        due = (before_sla.resolution_policy_id, before_sla.resolution_due_at)
    write = ticket_events.add_history

    def fail(session, **kwargs):
        write(session, **kwargs)
        session.flush()
        session.execute(text("SELECT 1 / 0"))

    monkeypatch.setattr(ticket_events, "add_history", fail)
    with scenario.database.sessions() as session, pytest.raises(DBAPIError):
        if action == "assign":
            scenario.assign(session, scenario.first_agent)
        elif action == "reassign":
            scenario.reassign(session, scenario.first_admin, scenario.second_agent.user_id)
        else:
            scenario.priority(session, scenario.first_admin, TicketPriority.CRITICAL)
    with scenario.database.sessions() as session:
        after = session.get(Ticket, scenario.ticket_id)
        assert (
            after.assigned_agent_id,
            after.priority,
            after.assigned_at,
            after.updated_at,
        ) == original_fields
        sla = session.get(TicketSLA, scenario.ticket_id)
        assert (sla.resolution_policy_id, sla.resolution_due_at) == due
        assert _events(session, scenario, event) == []
