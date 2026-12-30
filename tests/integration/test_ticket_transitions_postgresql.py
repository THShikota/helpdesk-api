from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import timedelta
from threading import Barrier, Event
from uuid import uuid4

import pytest
from sqlalchemy import delete, select, text
from sqlalchemy.exc import DBAPIError

from app.core.config import Settings
from app.core.security.tokens import AccessTokenClaims
from app.db.locks import ADMINISTRATION_LOCK, lock_domain
from app.db.session import Database, DatabaseUnavailableError
from app.domain.auth import AuthenticationError, AuthFailure
from app.domain.enums import (
    HistoryEvent,
    HistoryVisibility,
    InteractionOrigin,
    TicketPriority,
    TicketStatus,
    UserRole,
)
from app.domain.tickets import TicketError, TicketFailure
from app.domain.users import UserFailure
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
REASON = "Ocorrência confirmada novamente após atendimento."
SOLUTION = "á" * 5000


@dataclass(frozen=True)
class Scenario:
    database: Database
    settings: Settings
    admin: AccessTokenClaims
    other_admin: AccessTokenClaims
    agent: AccessTokenClaims
    other_agent: AccessTokenClaims
    owner: AccessTokenClaims
    ticket_id: int

    def apply(self, session, target, *, actor=None, **fields):
        return ticket_transitions.transition_ticket(
            session,
            self.settings,
            actor or self.admin,
            self.ticket_id,
            TicketTransition.model_validate({"target_status": target, **fields}),
        )

    def start(self):
        with self.database.sessions() as session:
            ticket_operations.assign_ticket(
                session, self.settings, self.admin, self.ticket_id, self.agent.user_id
            )
            return self.apply(session, "IN_PROGRESS", actor=self.agent)

    def resolve(self, *, actor=None):
        with self.database.sessions() as session:
            return self.apply(session, "RESOLVED", actor=actor, resolution_description=SOLUTION)


@pytest.fixture
def scenario(isolated_database):
    target, _ = isolated_database
    target.require_reset_permission()
    database = target.database
    prefix = f"transition-{uuid4().hex}"
    emails = [f"{prefix}-{i}@example.com" for i in range(5)]
    roles = (UserRole.ADMIN, UserRole.ADMIN, UserRole.AGENT, UserRole.AGENT, UserRole.REQUESTER)
    settings = Settings(
        environment="test",
        database_lock_timeout_seconds=15,
        database_write_statement_timeout_seconds=20,
    )
    try:
        with database.sessions.begin() as session:
            people = [
                User(name="Pessoa de teste", email=email, role=role, password_hash="ficticio")
                for email, role in zip(emails, roles, strict=True)
            ]
            category = Category(name=prefix)
            session.add_all([*people, category])
            session.flush()
            created = ticket_events.operation_time(session) - timedelta(days=1)
            session.add_all(
                [
                    SLAPolicy(
                        priority=priority,
                        version=1,
                        created_at=created,
                        first_response_minutes=minutes,
                        resolution_minutes=minutes * 2,
                        created_by=people[0].id,
                    )
                    for priority, minutes in (
                        (TicketPriority.MEDIUM, 240),
                        (TicketPriority.HIGH, 120),
                    )
                ]
            )
            claims = [AccessTokenClaims(row.id, row.token_version, 0, 1) for row in people]
            category_id = category.id
        with database.sessions() as session:
            ticket = ticket_service.open_ticket(
                session,
                settings,
                claims[-1],
                TicketCreate(
                    title="Solução de rede",
                    description="Equipamento sem conexão.",
                    category_id=category_id,
                    priority=TicketPriority.MEDIUM,
                ),
            )
        yield Scenario(database, settings, *claims, ticket.id)
    finally:
        with database.sessions.begin() as session:
            owner_ids = select(User.id).where(User.email.in_(emails))
            ticket_ids = select(Ticket.id).where(Ticket.requester_id.in_(owner_ids))
            for model in (TicketInteraction, TicketHistory, TicketSLA):
                session.execute(delete(model).where(model.ticket_id.in_(ticket_ids)))
            session.execute(delete(Ticket).where(Ticket.requester_id.in_(owner_ids)))
            session.execute(delete(SLAPolicy).where(SLAPolicy.created_by.in_(owner_ids)))
            session.execute(delete(Category).where(Category.name == prefix))
            session.execute(delete(User).where(User.email.in_(emails)))


def _history(session, scenario, *events):
    return list(
        session.scalars(
            select(TicketHistory)
            .where(
                TicketHistory.ticket_id == scenario.ticket_id,
                TicketHistory.event_type.in_(events),
            )
            .order_by(TicketHistory.id)
        )
    )


def _interactions(session, scenario):
    return list(
        session.scalars(
            select(TicketInteraction)
            .where(
                TicketInteraction.ticket_id == scenario.ticket_id,
            )
            .order_by(TicketInteraction.id)
        )
    )


def _run(scenario, action):
    with scenario.database.sessions() as session:
        try:
            return action(session)
        except (TicketError, AuthenticationError) as exc:
            assert not session.in_transaction()
            return exc.reason
        except DatabaseUnavailableError:
            assert not session.in_transaction()
            return "transient"


def _race(scenario, left, right):
    barrier = Barrier(2, timeout=10)

    def enter(action):
        barrier.wait()
        return _run(scenario, action)

    with ThreadPoolExecutor(max_workers=2) as pool:
        return list(pool.map(enter, (left, right)))


def test_resolution_reopen_and_resolution_preserve_communications_and_original_sla(scenario):
    scenario.start()
    original = scenario.resolve(actor=scenario.agent)
    with scenario.database.sessions() as session:
        ticket = session.get(Ticket, scenario.ticket_id)
        start = ticket.started_at
        sla = session.get(TicketSLA, scenario.ticket_id)
        preserved = (
            sla.first_response_at,
            sla.first_response_met,
            sla.response_policy_id,
            sla.resolution_due_at,
            sla.resolution_policy_id,
        )
        assert sla.resolution_met is True and sla.first_response_at == original.resolved_at
        reopened = scenario.apply(session, "IN_PROGRESS", actor=scenario.owner, reason=REASON)
        assert reopened.resolved_at is reopened.resolution_description is None
        assert session.get(TicketSLA, scenario.ticket_id).resolution_met is None
        (snapshot,) = _history(session, scenario, HistoryEvent.TICKET_REOPENED)
        assert snapshot.previous_values["resolution_description"] == SOLUTION
        assert snapshot.previous_values["resolution_policy_id"] == preserved[-1]
        assert snapshot.previous_values["resolution_met"] is True
        assert len(_interactions(session, scenario)) == 1
    final = scenario.resolve()
    with scenario.database.sessions() as session:
        sla = session.get(TicketSLA, scenario.ticket_id)
        comments = _interactions(session, scenario)
        assert [
            (item.origin, item.content, item.created_at, item.author_id) for item in comments
        ] == [
            (InteractionOrigin.RESOLUTION, SOLUTION, original.resolved_at, scenario.agent.user_id),
            (InteractionOrigin.RESOLUTION, SOLUTION, final.resolved_at, scenario.admin.user_id),
        ]
        assert (
            sla.first_response_at,
            sla.first_response_met,
            sla.response_policy_id,
            sla.resolution_due_at,
            sla.resolution_policy_id,
        ) == preserved
        assert session.get(Ticket, scenario.ticket_id).started_at == start
        assert len(_history(session, scenario, HistoryEvent.TICKET_RESOLVED)) == 2
        assert _history(session, scenario, HistoryEvent.PUBLIC_COMMENT_ADDED) == []


@pytest.mark.parametrize("failure", ["update_ticket", "comment", "sla", "history"])
def test_rollback_after_real_transition_writes(scenario, monkeypatch, failure):
    scenario.start()
    module, function = {
        "update_ticket": (tickets, "update_ticket"),
        "comment": (ticket_events, "add_resolution_comment"),
        "sla": (tickets, "update_ticket"),
        "history": (ticket_events, "add_history"),
    }[failure]
    original = getattr(module, function)

    def fail(session, *args, **kwargs):
        if failure == "sla":
            sla = session.get(TicketSLA, scenario.ticket_id)
            sla.first_response_met = not sla.first_response_met
            session.flush()
        original(session, *args, **kwargs)
        session.flush()
        session.execute(text("SELECT 1 / 0"))

    monkeypatch.setattr(module, function, fail)
    with pytest.raises(DBAPIError):
        scenario.resolve()
    with scenario.database.sessions() as session:
        assert session.get(Ticket, scenario.ticket_id).status == TicketStatus.IN_PROGRESS
        sla = session.get(TicketSLA, scenario.ticket_id)
        assert sla.first_response_at is sla.resolution_met is None
        assert _interactions(session, scenario) == []
        assert _history(session, scenario, HistoryEvent.TICKET_RESOLVED) == []


def test_administrative_reopening_with_ineligible_agent_stores_private_reassignment(scenario):
    scenario.start()
    scenario.resolve()
    with scenario.database.sessions() as session:
        administration.change_activation(
            session, scenario.settings, scenario.admin, scenario.agent.user_id, False
        )
        with pytest.raises(TicketError) as err:
            scenario.apply(session, "IN_PROGRESS", actor=scenario.owner, reason=REASON)
        assert err.value.reason == TicketFailure.AGENT_UNAVAILABLE
        opened = scenario.apply(
            session, "IN_PROGRESS", agent_id=scenario.other_agent.user_id, reason=REASON
        )
        assert (
            opened.assigned_agent.id == scenario.other_agent.user_id and opened.resolved_at is None
        )
        private, public = _history(
            session, scenario, HistoryEvent.TICKET_REASSIGNED, HistoryEvent.TICKET_REOPENED
        )
        assert private.visibility == HistoryVisibility.INTERNAL and private.reason == REASON
        assert public.visibility == HistoryVisibility.PUBLIC and public.reason is None
        assert (
            private.created_at
            == public.created_at
            == session.get(Ticket, scenario.ticket_id).assigned_at
        )
        assert len(_interactions(session, scenario)) == 1


@pytest.mark.parametrize(
    "race", ["resolve-resolve", "resolve-cancel", "reopen-close", "wait-resolve"]
)
def test_incompatible_transitions_commit_a_single_effect(scenario, race):
    scenario.start()
    if race == "reopen-close":
        scenario.resolve()
        left = ("IN_PROGRESS", {"reason": REASON})
        right = ("CLOSED", {})
    else:
        left = ("RESOLVED", {"resolution_description": SOLUTION})
        right = {
            "resolve-resolve": left,
            "resolve-cancel": ("CANCELED", {"reason": REASON}),
            "wait-resolve": ("WAITING_REQUESTER", {}),
        }[race]

    results = _race(
        scenario,
        lambda s: scenario.apply(s, left[0], **left[1]),
        lambda s: scenario.apply(s, right[0], actor=scenario.other_admin, **right[1]),
    )
    assert results.count(TicketFailure.INVALID_TRANSITION) == 1
    winner = next(result for result in results if result != TicketFailure.INVALID_TRANSITION)
    with scenario.database.sessions() as session:
        final = session.get(Ticket, scenario.ticket_id)
        assert final.status == winner.status
        assert len(_interactions(session, scenario)) == int(
            race == "reopen-close" or winner.status == TicketStatus.RESOLVED
        )
        events = _history(
            session,
            scenario,
            HistoryEvent.TICKET_RESOLVED,
            HistoryEvent.TICKET_CANCELED,
            HistoryEvent.TICKET_CLOSED,
            HistoryEvent.TICKET_REOPENED,
            HistoryEvent.STATUS_CHANGED,
        )
        assert len(events) == (3 if race == "reopen-close" else 2)


@pytest.mark.parametrize("operation", ["assign", "reassign"])
def test_assignee_changed_after_preliminary_lookup_returns_transient_without_history(
    scenario, monkeypatch, operation
):
    if operation == "reassign":
        scenario.start()
    original = users.lock_users
    reached = Event()

    def watch(session, *ids):
        if scenario.other_admin.user_id in ids:
            reached.set()
        return original(session, *ids)

    monkeypatch.setattr(users, "lock_users", watch)
    with ThreadPoolExecutor(max_workers=1) as pool, scenario.database.sessions() as holder:
        original(
            holder,
            scenario.admin.user_id,
            scenario.other_admin.user_id,
            scenario.agent.user_id,
            scenario.other_agent.user_id,
        )
        destination = "IN_PROGRESS" if operation == "assign" else "RESOLVED"
        data = {} if operation == "assign" else {"resolution_description": SOLUTION}
        pending = pool.submit(
            _run,
            scenario,
            lambda s: scenario.apply(s, destination, actor=scenario.other_admin, **data),
        )
        assert reached.wait(10)
        if operation == "assign":
            ticket_operations.assign_ticket(
                holder,
                scenario.settings,
                scenario.admin,
                scenario.ticket_id,
                scenario.other_agent.user_id,
            )
        else:
            ticket_operations.reassign_ticket(
                holder,
                scenario.settings,
                scenario.admin,
                scenario.ticket_id,
                ReassignAgent(agent_id=scenario.other_agent.user_id, reason=REASON),
            )
        assert pending.result(timeout=15) == "transient"
    with scenario.database.sessions() as session:
        row = session.get(Ticket, scenario.ticket_id)
        assert row.assigned_agent_id == scenario.other_agent.user_id
        assert row.status == (
            TicketStatus.OPEN if operation == "assign" else TicketStatus.IN_PROGRESS
        )
        assert _interactions(session, scenario) == []
        assert _history(session, scenario, HistoryEvent.TICKET_RESOLVED) == []


def test_priority_and_resolution_use_the_persisted_deadline_in_commit_order(scenario):
    scenario.start()
    results = _race(
        scenario,
        lambda s: scenario.apply(s, "RESOLVED", resolution_description=SOLUTION),
        lambda s: ticket_operations.change_priority(
            s, scenario.settings, scenario.other_admin, scenario.ticket_id, TicketPriority.HIGH
        ),
    )
    assert results[0].status == TicketStatus.RESOLVED
    with scenario.database.sessions() as session:
        row = session.get(Ticket, scenario.ticket_id)
        sla = session.get(TicketSLA, scenario.ticket_id)
        if results[1] == TicketFailure.NOT_EDITABLE:
            assert row.priority == TicketPriority.MEDIUM
        else:
            assert row.priority == TicketPriority.HIGH
        assert sla.resolution_met == (row.resolved_at <= sla.resolution_due_at)
        assert len(_interactions(session, scenario)) == 1


@pytest.mark.parametrize("winner", ["reopen", "disable"])
def test_reopen_serializes_with_concurrent_agent_deactivation(scenario, monkeypatch, winner):
    scenario.start()
    scenario.resolve()
    original = users.lock_users
    reached = Event()

    def reopen(session):
        return scenario.apply(session, "IN_PROGRESS", actor=scenario.owner, reason=REASON)

    def disable(session):
        return administration.change_activation(
            session, scenario.settings, scenario.admin, scenario.agent.user_id, False
        )

    with ThreadPoolExecutor(max_workers=1) as pool, scenario.database.sessions() as holder:
        if winner == "disable":
            lock_domain(holder, ADMINISTRATION_LOCK)
            original(holder, scenario.admin.user_id, scenario.agent.user_id)
        else:
            original(holder, scenario.owner.user_id, scenario.agent.user_id)

        def watch(session, *ids):
            if session is not holder and scenario.agent.user_id in ids:
                reached.set()
            return original(session, *ids)

        monkeypatch.setattr(users, "lock_users", watch)
        if winner == "disable":
            losing = pool.submit(_run, scenario, reopen)
            assert reached.wait(10)
            disable(holder)
            assert losing.result(timeout=15) == TicketFailure.AGENT_UNAVAILABLE
        else:

            def reject_deactivation(session):
                from app.domain.users import UserManagementError

                with pytest.raises(UserManagementError) as err:
                    disable(session)
                assert not session.in_transaction()
                return err.value.reason

            losing = pool.submit(_run, scenario, reject_deactivation)
            assert reached.wait(10)
            assert reopen(holder).status == TicketStatus.IN_PROGRESS
            assert losing.result(timeout=15) == UserFailure.HAS_ACTIVE_TICKETS
    with scenario.database.sessions() as session:
        assert session.get(User, scenario.agent.user_id).is_active is (winner == "reopen")
        assert len(_history(session, scenario, HistoryEvent.TICKET_REOPENED)) == (
            winner == "reopen"
        )


def test_revoked_actor_cannot_complete_transition_after_lock(scenario, monkeypatch):
    scenario.start()
    original = users.lock_users
    reached = Event()

    def watch(session, *ids):
        if scenario.admin.user_id in ids and scenario.agent.user_id in ids:
            reached.set()
        return original(session, *ids)

    def pending(session):
        assert auth.identify_user(session, scenario.admin).role == UserRole.ADMIN
        return scenario.apply(session, "RESOLVED", resolution_description=SOLUTION)

    monkeypatch.setattr(users, "lock_users", watch)
    with ThreadPoolExecutor(max_workers=1) as pool, scenario.database.sessions() as holder:
        lock_domain(holder, ADMINISTRATION_LOCK)
        original(holder, scenario.admin.user_id, scenario.other_admin.user_id)
        future = pool.submit(_run, scenario, pending)
        assert reached.wait(10)
        administration.change_role(
            holder,
            scenario.settings,
            scenario.other_admin,
            scenario.admin.user_id,
            UserRole.REQUESTER,
        )
        assert future.result(timeout=15) == AuthFailure.REVOKED_TOKEN
    with scenario.database.sessions() as session:
        assert _interactions(session, scenario) == []
        assert session.get(Ticket, scenario.ticket_id).status == TicketStatus.IN_PROGRESS
