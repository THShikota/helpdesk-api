from collections.abc import Iterator
from datetime import timedelta
from ipaddress import ip_address
from pathlib import Path

import pytest
from alembic.config import Config
from alembic.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy import (
    CheckConstraint,
    Connection,
    UniqueConstraint,
    delete,
    func,
    inspect,
    select,
    text,
)
from sqlalchemy.exc import IntegrityError

from alembic import command
from app.db import seed_data
from app.db.base import Base
from app.db.index_comparison import category_trim_characters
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
from scripts import bootstrap

pytestmark = pytest.mark.postgres_integration
PROJECT = Path(__file__).resolve().parents[2]


@pytest.fixture(scope="module")
def isolated_database() -> Iterator[tuple[DatabaseTarget, Config]]:
    target = load_database_target(expected_environment="test")
    target.require_reset_permission()
    config = Config(str(PROJECT / "alembic.ini"))
    try:
        with target.database.engine.begin() as connection:
            connection.execute(text("SET TRANSACTION READ ONLY"))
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
    head = ScriptDirectory.from_config(config).get_current_head()
    assert head is not None
    with target.database.engine.connect() as connection:
        assert MigrationContext.configure(connection).get_current_heads() == (head,)
        _assert_catalog_matches(connection)
        collation = connection.execute(
            text("SELECT lower(normalize('AÇÃO') COLLATE \"und-x-icu\")")
        ).scalar_one()
        assert collation == "ação"
    command.check(config)

    command.downgrade(config, "base")
    with target.database.engine.connect() as connection:
        assert set(inspect(connection).get_table_names()) == {"alembic_version"}
        assert MigrationContext.configure(connection).get_current_heads() == ()
    command.upgrade(config, "head")
    command.check(config)
    with target.database.engine.connect() as connection:
        assert MigrationContext.configure(connection).get_current_heads() == (head,)
        _assert_catalog_matches(connection)


def _assert_catalog_matches(connection: Connection) -> None:
    schema = inspect(connection)
    assert set(schema.get_table_names()) == set(Base.metadata.tables) | {"alembic_version"}
    for name, table in Base.metadata.tables.items():
        columns = {item["name"]: item for item in schema.get_columns(name)}
        assert set(columns) == set(table.columns.keys())
        for column in table.columns:
            reflected = columns[column.name]
            assert reflected["nullable"] == column.nullable
            actual_type = reflected["type"].compile(connection.dialect).split(" COLLATE ", 1)[0]
            expected_type = column.type.compile(connection.dialect).split(" COLLATE ", 1)[0]
            assert actual_type == expected_type, (name, column.name)
            assert bool(reflected.get("identity")) == (column.identity is not None)
            if column.identity is not None:
                assert reflected["identity"]["always"] is True
            else:
                assert (reflected.get("default") is None) == (column.server_default is None)
        pk = schema.get_pk_constraint(name)
        assert (pk["name"], pk["constrained_columns"]) == (
            table.primary_key.name,
            list(table.primary_key.columns.keys()),
        )
        fks = {item["name"]: item for item in schema.get_foreign_keys(name)}
        assert set(fks) == {fk.name for fk in table.foreign_key_constraints}
        for fk in table.foreign_key_constraints:
            actual = fks[fk.name]
            elements = list(fk.elements)
            assert actual["constrained_columns"] == [item.parent.name for item in elements]
            assert actual["referred_table"] == elements[0].column.table.name
            assert actual["referred_columns"] == [item.column.name for item in elements]
            assert actual["options"] == {"onupdate": "RESTRICT", "ondelete": "RESTRICT"}
        assert {constraint["name"] for constraint in schema.get_check_constraints(name)} == {
            constraint.name
            for constraint in table.constraints
            if isinstance(constraint, CheckConstraint)
        }
        assert {
            (item["name"], tuple(item["column_names"]))
            for item in schema.get_unique_constraints(name)
        } == {
            (constraint.name, tuple(constraint.columns.keys()))
            for constraint in table.constraints
            if isinstance(constraint, UniqueConstraint)
        }
        indexes = {
            item["name"]: item
            for item in schema.get_indexes(name)
            if not item.get("duplicates_constraint")
        }
        assert set(indexes) == {index.name for index in table.indexes}
        for index in table.indexes:
            actual = indexes[index.name]
            assert actual["unique"] == index.unique
            predicate = actual.get("dialect_options", {}).get("postgresql_where")
            expected = index.dialect_options["postgresql"].get("where")
            ignore_deparser_format = str.maketrans("", "", " ()\n\t")
            assert str(predicate).translate(ignore_deparser_format) == str(expected).translate(
                ignore_deparser_format
            )
            if index.name == "uq_categories_normalized_name":
                expected_expression = str(
                    index.expressions[0].compile(
                        dialect=connection.dialect,
                        compile_kwargs={"literal_binds": True, "include_table": False},
                    )
                )
                assert category_trim_characters(actual["expressions"][0]) == (
                    category_trim_characters(expected_expression)
                ), repr(actual["expressions"][0])
                assert category_trim_characters(expected_expression) is not None
            else:
                assert actual["column_names"] == [column.name for column in index.expressions]
    assert connection.scalar(
        text(
            "SELECT attcollation = 'pg_catalog.\"C\"'::regcollation "
            "FROM pg_attribute WHERE attrelid = 'public.users'::regclass AND attname = 'email'"
        )
    )
    assert (
        connection.scalar(
            text(
                "SELECT count(*) FROM pg_constraint WHERE connamespace = 'public'::regnamespace "
                "AND NOT convalidated"
            )
        )
        == 0
    )


def test_seeds_constraints_types_and_rollback(isolated_database, monkeypatch) -> None:
    target, _ = isolated_database
    session_factory = target.database.sessions
    credentials = AdminCredentials(
        "Pessoa Teste", "fictitious@example.com", "senha-de-teste-ficticia"
    )
    with monkeypatch.context() as context:

        def fail_after_insertions(session, _admin_id):
            session.flush()
            assert session.scalar(select(func.count()).select_from(User)) == 1
            assert session.scalar(select(func.count()).select_from(Category)) == 7
            raise seed_data.SeedError("falha induzida após gravar os dados")

        context.setattr(seed_data, "_seed_policies", fail_after_insertions)
        with (
            pytest.raises(seed_data.SeedError, match="falha induzida"),
            session_factory.begin() as session,
        ):
            target.verify(session.connection())
            initialize_data(session, credentials)

    with session_factory.begin() as session:
        target.verify(session.connection())
        for model in (User, Category, SLAPolicy):
            assert session.scalar(select(func.count()).select_from(model)) == 0
        assert initialize_data(session, credentials) == SeedSummary(True, 7, 4)
        assert {
            (policy.priority, policy.first_response_minutes, policy.resolution_minutes)
            for policy in session.scalars(select(SLAPolicy))
        } == {(priority, *minutes) for priority, minutes in seed_data.INITIAL_SLA.items()}
        category = session.scalar(select(Category).where(Category.name == "Hardware"))
        category.is_active = False
        category.deactivated_at = session.scalar(select(text("clock_timestamp()")))
        admin = session.scalar(select(User))
        original_hash = admin.password_hash
        assert seed_data.PASSWORD_HASH.verify(credentials.password, original_hash)
        admin_id = admin.id
        category_id = category.id
        old_policy = session.scalar(
            select(SLAPolicy).where(SLAPolicy.priority == TicketPriority.LOW)
        )
        old_policy.is_active = False
        session.flush()
        session.add(
            SLAPolicy(
                priority=TicketPriority.LOW,
                version=2,
                first_response_minutes=500,
                resolution_minutes=4325,
                created_by=admin_id,
            )
        )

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
        policy = session.scalar(
            select(SLAPolicy).where(SLAPolicy.priority == TicketPriority.LOW, SLAPolicy.is_active)
        )
        assert (policy.version, policy.first_response_minutes, policy.resolution_minutes) == (
            2,
            500,
            4325,
        )
        response_due = ticket.created_at + timedelta(minutes=policy.first_response_minutes)
        session.add_all(
            [
                TicketSLA(
                    ticket_id=ticket_id,
                    response_policy_id=policy.id,
                    resolution_policy_id=policy.id,
                    first_response_due_at=response_due,
                    first_response_at=response_due,
                    first_response_met=True,
                    resolution_due_at=ticket.created_at
                    + timedelta(minutes=policy.resolution_minutes),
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
            version=3,
            first_response_minutes=480,
            resolution_minutes=4320,
            created_by=admin_id,
        ),
    ):
        with pytest.raises(IntegrityError), session_factory.begin() as session:
            target.verify(session.connection())
            session.add(invalid)
            session.flush()

    with session_factory.begin() as session:
        target.verify(session.connection())
        statements = (
            ("UPDATE users SET role='INVALID'", "ck_users_role"),
            (
                "UPDATE tickets SET status='INVALID', resolved_at=NULL, "
                "resolution_description=NULL",
                "ck_tickets_status",
            ),
            ("UPDATE tickets SET priority='INVALID'", "ck_tickets_priority"),
            ("UPDATE tickets SET title='x'", "ck_tickets_title"),
            (
                "UPDATE ticket_interactions SET origin='MANUAL'",
                "ck_ticket_interactions_content_by_origin",
            ),
            ("UPDATE ticket_slas SET first_response_met=false", "ck_ticket_slas_response_result"),
        )
        for statement, constraint in statements:
            with pytest.raises(IntegrityError) as error, session.begin_nested():
                session.execute(text(statement))
            assert error.value.orig.diag.constraint_name == constraint
        with pytest.raises(IntegrityError) as error, session.begin_nested():
            session.execute(
                text(
                    "INSERT INTO users (name, email, password_hash, role) "
                    "SELECT name, email, password_hash, role FROM users WHERE id = :id"
                ),
                {"id": admin_id},
            )
        assert error.value.orig.diag.constraint_name == "uq_users_email"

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
        assert session.scalar(select(func.count()).select_from(User)) == 1
        assert session.scalar(select(func.count()).select_from(Category)) == 7
        assert session.scalar(select(func.count()).select_from(SLAPolicy)) == 5
    assert bootstrap.run(verify_only=True) == "Dados iniciais verificados."
