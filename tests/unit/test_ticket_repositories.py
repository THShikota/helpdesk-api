from datetime import UTC, datetime, timedelta, timezone
from unittest.mock import Mock

import pytest
from sqlalchemy.dialects import postgresql
from sqlalchemy.orm import Session

from app.domain.enums import HistoryEvent, HistoryVisibility, TicketPriority, TicketStatus, UserRole
from app.models import SLAPolicy, Ticket
from app.repositories import ticket_events, tickets
from app.schemas.tickets import TicketCreate, TicketFilters

NOW = datetime(2026, 12, 29, 12, tzinfo=UTC)


def statement(mock):
    return mock.call_args.args[0].compile(dialect=postgresql.dialect())


def test_ticket_projection_and_owner_scope_are_applied_in_sql():
    session = Mock(spec=Session)
    result = {"id": 42}
    session.execute.return_value.mappings.return_value.one_or_none.return_value = result
    assert tickets.get_public_ticket(session, 42, 5, UserRole.REQUESTER) == result
    compiled = statement(session.execute)
    sql = str(compiled)
    assert "WHERE tickets.requester_id =" in sql and "AND tickets.id =" in sql
    assert "LEFT OUTER JOIN users AS assignee" in sql
    assert "JOIN categories" in sql and "categories.is_active" not in sql
    assert "password_hash" not in sql and "token_version" not in sql and ".email" not in sql
    assert sorted(value for value in compiled.params.values() if type(value) is int) == [5, 42]
    for role in (UserRole.AGENT, UserRole.ADMIN):
        tickets.get_public_ticket(session, 42, 5, role)
        assert "WHERE tickets.id =" in str(statement(session.execute))


@pytest.mark.parametrize(
    ("ordered", "enum"), [("status", TicketStatus), ("priority", TicketPriority)]
)
def test_filters_search_and_enum_order_use_one_sql_snapshot(ordered, enum):
    session = Mock(spec=Session)
    session.execute.return_value.mappings.return_value.all.return_value = [
        {"id": None, "total_items": 7}
    ]
    filters = TicketFilters(
        page=3,
        page_size=7,
        category_id=12,
        status="OPEN",
        priority="HIGH",
        requester_id=5,
        assigned_agent_id=9,
        unassigned=False,
        created_from="2026-12-01T00:00:00Z",
        created_to="2027-01-01T00:00:00Z",
        search="rede%_/a",
        sort_by=ordered,
        sort_order="asc",
    )
    assert tickets.list_public_tickets(session, filters, 5, UserRole.REQUESTER) == (7, [])
    session.execute.assert_called_once()
    compiled = statement(session.execute)
    sql = str(compiled)
    assert "LEFT OUTER JOIN" in sql and "SELECT count(*) AS total_items" in sql
    assert sql.count("tickets.requester_id =") >= 4
    assert sql.count("tickets.assigned_agent_id IS NOT NULL") == 2
    assert sql.count("tickets.created_at >=") == sql.count("tickets.created_at <") == 2
    assert sql.count("tickets.title ILIKE") == sql.count("tickets.description ILIKE") == 2
    assert "rede/%/_//a" in compiled.params.values() and "rede%" not in sql
    assert f"CASE tickets.{ordered}" in sql
    assert f"{ordered}_order ASC, anon_2.id ASC" in sql
    rank_sequence = [value for key, value in compiled.params.items() if key.startswith("param")]
    assert rank_sequence[: len(enum) * 2] == [
        value for ranked in enumerate(enum) for value in ranked[::-1]
    ]


def test_default_listing_and_unassigned_filter():
    session = Mock(spec=Session)
    row = {"id": 42, "total_items": 1}
    session.execute.return_value.mappings.return_value.all.return_value = [row]
    assert tickets.list_public_tickets(session, TicketFilters(), 1, UserRole.ADMIN) == (1, [row])
    sql = str(statement(session.execute))
    assert "ORDER BY tickets.created_at DESC, tickets.id DESC" in sql
    assert "WHERE" not in sql
    tickets.list_public_tickets(session, TicketFilters(unassigned=True), 1, UserRole.AGENT)
    assert str(statement(session.execute)).count("tickets.assigned_agent_id IS NULL") == 2


def test_ticket_lock_reloads_row_and_mutations_do_not_commit():
    session = Mock(spec=Session)
    session.scalar.return_value = Ticket(id=42)
    assert tickets.get_edit_target(session, 42, 5, UserRole.REQUESTER, lock=True).id == 42
    query = session.scalar.call_args.args[0]
    assert str(query).endswith("FOR UPDATE")
    assert "tickets.requester_id =" in str(query)
    assert query.get_execution_options()["populate_existing"]
    tickets.get_edit_target(session, 42, 5, UserRole.AGENT, lock=False)
    assert "FOR UPDATE" not in str(session.scalar.call_args.args[0])
    data = TicketCreate(
        title="Impressão", description="Impressora desligada", category_id=3, priority="LOW"
    )
    created = tickets.add_ticket(session, data, 5, NOW)
    assert created.status == TicketStatus.OPEN
    assert created.assigned_agent_id is None
    assert created.requester_id == 5 and created.created_at == created.updated_at == NOW
    session.add.assert_called_once_with(created)
    session.flush.assert_called_once_with()
    tickets.update_ticket(session, 42, {"title": "Fila de impressão"}, NOW)
    compiled = statement(session.execute)
    assert str(compiled).startswith("UPDATE tickets SET title=")
    assert compiled.params == {"title": "Fila de impressão", "updated_at": NOW, "id_1": 42}
    session.commit.assert_not_called()


def test_sla_policy_uses_historical_version_and_creates_linked_pending_deadlines():
    session = Mock(spec=Session)
    session.execute.return_value.scalar_one.return_value = NOW.astimezone(
        timezone(timedelta(hours=-3))
    )
    assert ticket_events.operation_time(session).tzinfo is UTC
    assert "clock_timestamp" in str(statement(session.execute))
    policy = SLAPolicy(id=8, first_response_minutes=19, resolution_minutes=45)
    session.scalar.return_value = policy
    assert ticket_events.policy_at(session, TicketPriority.LOW, NOW) is policy
    sql = str(statement(session.scalar))
    assert "sla_policies.priority =" in sql and "sla_policies.created_at <=" in sql
    assert "ORDER BY sla_policies.created_at DESC, sla_policies.version DESC" in sql
    assert "is_active" not in sql.split("WHERE")[1]
    ticket_events.add_initial_sla(session, 42, policy, NOW)
    sla = session.add.call_args.args[0]
    assert (sla.response_policy_id, sla.resolution_policy_id, sla.ticket_id) == (8, 8, 42)
    assert sla.first_response_due_at == NOW + timedelta(minutes=19)
    assert sla.resolution_due_at == NOW + timedelta(minutes=45)
    assert sla.first_response_at is sla.first_response_met is sla.resolution_met is None
    assert sla.evaluation_stopped_at is None and sla.created_at == sla.updated_at == NOW
    ticket_events.add_history(
        session,
        ticket_id=42,
        actor_id=3,
        event=HistoryEvent.TICKET_CREATED,
        at=NOW,
        previous=None,
        current={"status": "OPEN", "priority": "LOW", "category_id": 4},
    )
    event = session.add.call_args.args[0]
    assert event.actor_id == 3 and event.ticket_id == 42 and event.created_at == NOW
    assert event.visibility == HistoryVisibility.PUBLIC and event.reason is None
    assert event.previous_values is None
    assert event.new_values == {"status": "OPEN", "priority": "LOW", "category_id": 4}
    session.commit.assert_not_called()


@pytest.mark.parametrize("delta", [None, -1, 0, 1])
def test_opening_time_cannot_precede_latest_visible_policy(delta, caplog):
    session = Mock(spec=Session)
    latest = None if delta is None else NOW + timedelta(microseconds=delta)
    session.execute.return_value.one.return_value = (NOW, latest)
    expected = NOW + timedelta(microseconds=1) if delta == 1 else NOW
    assert ticket_events.opening_time(session) == expected
    sql = str(statement(session.execute))
    assert "clock_timestamp()" in sql and "max(sla_policies.created_at)" in sql
    assert ("anterior à última vigência" in caplog.text) is (delta == 1)
