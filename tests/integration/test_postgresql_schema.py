from collections.abc import Iterator
from datetime import timedelta
from ipaddress import ip_address
from pathlib import Path

import pytest
from alembic.config import Config
from alembic.migration import MigrationContext
from sqlalchemy import delete, inspect, select, text
from sqlalchemy.exc import IntegrityError

from alembic import command
from app.db.base import Base
from app.db.seed_data import AdminCredentials, SeedSummary, initialize_data, verify_initial_data
from app.db.targets import DatabaseTarget, UnsafeDatabaseTarget, load_database_target
from app.domain.enums import (
    HistoryEvent,
    HistoryVisibility,
    InteractionOrigin,
    InteractionType,
    TicketPriority,
    TicketStatus,
)
from app.models import (
    Category,
    LoginAttempt,
    SLAPolicy,
    Ticket,
    TicketHistory,
    TicketInteraction,
    TicketSLA,
    User,
)

pytestmark = pytest.mark.postgres_integration
PROJECT = Path(__file__).resolve().parents[2]


@pytest.fixture
def isolated_database() -> Iterator[tuple[DatabaseTarget, Config]]:
    target = load_database_target(expected_environment="test")
    target.require_reset_permission()
    config = Config(str(PROJECT / "alembic.ini"))
    try:
        with target.database.engine.connect() as connection:
            target.verify(connection)
            schema = inspect(connection)
            tables = set(schema.get_table_names(schema="public")) - {"alembic_version"}
            if (
                tables
                or schema.get_view_names(schema="public")
                or MigrationContext.configure(connection).get_current_heads()
            ):
                raise UnsafeDatabaseTarget("A suíte exige um banco de teste dedicado e vazio.")
        command.upgrade(config, "head")
        try:
            yield target, config
        finally:
            command.downgrade(config, "base")
    finally:
        target.database.dispose()


def test_schema_matches_metadata_after_roundtrip(isolated_database) -> None:
    target, config = isolated_database
    command.check(config)
    with target.database.engine.connect() as connection:
        schema = inspect(connection)
        assert set(schema.get_table_names()) == set(Base.metadata.tables) | {"alembic_version"}
        for name, table in Base.metadata.tables.items():
            assert {item["name"] for item in schema.get_columns(name)} == set(table.columns.keys())
            reflected_indexes = {item["name"] for item in schema.get_indexes(name)}
            assert {index.name for index in table.indexes} <= reflected_indexes
            reflected_fks = {item["name"] for item in schema.get_foreign_keys(name)}
            assert {
                constraint.name for constraint in table.foreign_key_constraints
            } == reflected_fks
        collation = connection.execute(
            text("SELECT lower(normalize('AÇÃO') COLLATE \"und-x-icu\")")
        ).scalar_one()
        assert collation == "ação"

    command.downgrade(config, "base")
    with target.database.engine.connect() as connection:
        assert set(inspect(connection).get_table_names()) == {"alembic_version"}
    command.upgrade(config, "head")
    command.check(config)


def test_seeds_constraints_types_and_rollback(isolated_database) -> None:
    target, _ = isolated_database
    session_factory = target.database.sessions
    credentials = AdminCredentials(
        "Pessoa Teste", "fictitious@example.com", "senha-de-teste-ficticia"
    )
    with session_factory.begin() as session:
        target.verify(session.connection())
        assert initialize_data(session, credentials) == SeedSummary(True, 7, 4)
        category = session.scalar(select(Category).where(Category.name == "Hardware"))
        category.is_active = False
        category.deactivated_at = session.scalar(select(text("clock_timestamp()")))
        admin = session.scalar(select(User))
        original_hash = admin.password_hash
        admin_id = admin.id
        category_id = category.id

    with session_factory.begin() as session:
        target.verify(session.connection())
        assert initialize_data(session, credentials) == SeedSummary(False, 0, 0)
        assert session.get(User, admin_id).password_hash == original_hash
        assert session.get(Category, category_id).is_active is False
        verify_initial_data(session)
        solution = "s" * 5000
        ticket = Ticket(
            title="Falha de rede",
            description="Rede local sem conexão.",
            requester_id=admin_id,
            category_id=category_id,
            priority=TicketPriority.LOW,
            status=TicketStatus.RESOLVED,
            resolution_description=solution,
            resolved_at=session.scalar(select(text("clock_timestamp()"))),
        )
        session.add(ticket)
        session.flush()
        ticket_id = ticket.id
        policy = session.scalar(select(SLAPolicy).where(SLAPolicy.priority == TicketPriority.LOW))
        response_due = ticket.created_at + timedelta(hours=8)
        session.add_all(
            [
                TicketSLA(
                    ticket_id=ticket_id,
                    response_policy_id=policy.id,
                    resolution_policy_id=policy.id,
                    first_response_due_at=response_due,
                    first_response_at=response_due,
                    first_response_met=True,
                    resolution_due_at=ticket.created_at + timedelta(hours=72),
                    resolution_met=True,
                ),
                TicketHistory(
                    ticket_id=ticket_id,
                    actor_id=admin_id,
                    event_type=HistoryEvent.TICKET_CREATED,
                    visibility=HistoryVisibility.PUBLIC,
                    new_values={"title": ticket.title},
                ),
                TicketInteraction(
                    ticket_id=ticket_id,
                    author_id=admin_id,
                    interaction_type=InteractionType.PUBLIC_COMMENT,
                    origin=InteractionOrigin.RESOLUTION,
                    content=solution,
                ),
                LoginAttempt(
                    account_key="a" * 64, ip_address=ip_address("2001:db8::1"), succeeded=False
                ),
            ]
        )

    for invalid in (
        Category(name="\u00a0HARDWARE\u00a0"),
        Ticket(
            title="Falha de rede",
            description="Rede local sem conexão.",
            requester_id=-1,
            category_id=category_id,
            priority=TicketPriority.LOW,
        ),
        TicketInteraction(
            ticket_id=ticket_id,
            author_id=admin_id,
            interaction_type=InteractionType.INTERNAL_NOTE,
            origin=InteractionOrigin.RESOLUTION,
            content="x" * 5000,
        ),
        SLAPolicy(
            priority=TicketPriority.LOW,
            version=2,
            first_response_minutes=480,
            resolution_minutes=4320,
            created_by=admin_id,
        ),
    ):
        with pytest.raises(IntegrityError), session_factory.begin() as session:
            target.verify(session.connection())
            session.add(invalid)
            session.flush()

    with pytest.raises(IntegrityError), session_factory.begin() as session:
        target.verify(session.connection())
        session.execute(delete(User).where(User.id == admin_id))
    with pytest.raises(RuntimeError, match="rollback de teste"), session_factory.begin() as session:
        target.verify(session.connection())
        session.add(Category(name="Categoria de rollback"))
        session.flush()
        raise RuntimeError("rollback de teste")

    with session_factory() as session:
        history = session.scalar(select(TicketHistory))
        sla = session.get(TicketSLA, ticket_id)
        assert history.new_values == {"title": "Falha de rede"}
        assert history.created_at.utcoffset() is not None
        assert sla.first_response_at == sla.first_response_due_at
        assert sla.first_response_met is True
        assert session.scalar(select(TicketInteraction)).content == solution
        assert session.scalar(select(LoginAttempt)).ip_address == ip_address("2001:db8::1")
        assert (
            session.scalar(select(Category).where(Category.name == "Categoria de rollback")) is None
        )
