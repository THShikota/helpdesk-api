from io import StringIO
from itertools import pairwise
from pathlib import Path
from unittest.mock import Mock

from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import BigInteger, CheckConstraint, DateTime, ForeignKeyConstraint
from sqlalchemy.dialects import postgresql
from sqlalchemy.orm import configure_mappers
from sqlalchemy.schema import CreateIndex

from alembic import command
from app.db.base import Base
from app.models import Category, LoginAttempt, Ticket, TicketHistory, TicketSLA, User

PROJECT = Path(__file__).resolve().parents[2]
TABLES = (
    "users",
    "categories",
    "tickets",
    "ticket_interactions",
    "ticket_history",
    "sla_policies",
    "ticket_slas",
    "login_attempts",
)


def test_schema_metadata_cardinalities_and_postgresql_types() -> None:
    configure_mappers()
    assert set(Base.metadata.tables) == set(TABLES)
    for name, table in Base.metadata.tables.items():
        keys = list(table.primary_key.columns)
        assert len(keys) == 1
        assert isinstance(keys[0].type, BigInteger)
        if name == "ticket_slas":
            assert keys[0].name == "ticket_id"
            assert keys[0].identity is None
            assert len(keys[0].foreign_keys) == 1
        else:
            assert keys[0].name == "id" and keys[0].identity.always
        assert table.primary_key.name == f"pk_{name}"
        assert all(constraint.name for constraint in table.constraints)
        for constraint in table.constraints:
            if isinstance(constraint, ForeignKeyConstraint):
                assert constraint.ondelete == constraint.onupdate == "RESTRICT"
            if isinstance(constraint, CheckConstraint):
                assert str(constraint.name).startswith(f"ck_{name}_")
        for column in table.columns:
            if column.name.endswith("_at"):
                assert isinstance(column.type, DateTime) and column.type.timezone

    assert Category.tickets.property.uselist is True
    assert User.requested_tickets.property.uselist is True
    assert Ticket.assigned_agent.property.uselist is False
    assert Ticket.sla.property.uselist is False
    assert TicketSLA.response_policy.property.uselist is False
    assert isinstance(TicketHistory.previous_values.type, postgresql.JSONB)
    assert isinstance(LoginAttempt.ip_address.type, postgresql.INET)


def test_revision_chain_single_head_and_sql_offline(monkeypatch) -> None:
    blocked = Mock(side_effect=AssertionError("offline não abre conexão"))
    monkeypatch.setattr("app.db.session.create_engine", blocked)
    # Uma URL inválida também deve ser irrelevante à compilação offline.
    monkeypatch.setenv("DATABASE_URL", "url-invalida")
    out = StringIO()
    config = Config(str(PROJECT / "alembic.ini"), output_buffer=out)
    scripts = ScriptDirectory.from_config(config)
    revisions = list(reversed(list(scripts.walk_revisions())))
    assert len(revisions) == 6
    assert len(scripts.get_heads()) == 1
    assert revisions[0].down_revision is None
    for before, after in pairwise(revisions):
        assert after.down_revision == before.revision

    command.upgrade(config, "head", sql=True)
    statements = out.getvalue()
    assert statements.count("CREATE TABLE") == 9  # Inclui o controle do Alembic.
    assert statements.count("GENERATED ALWAYS AS IDENTITY") == 7
    assert [statements.index(f"CREATE TABLE {table} (") for table in TABLES] == sorted(
        statements.index(f"CREATE TABLE {table} (") for table in TABLES
    )
    assert "CREATE TYPE" not in statements
    assert "origin VARCHAR(10) NOT NULL" in statements
    assert "JSONB" in statements and "INET" in statements
    for table in Base.metadata.tables.values():
        for constraint in table.constraints:
            assert f"CONSTRAINT {constraint.name} " in statements
        for index in table.indexes:
            compiled = str(CreateIndex(index).compile(dialect=postgresql.dialect()))
            assert compiled in statements
    assert len([index for t in Base.metadata.tables.values() for index in t.indexes]) == 14

    out.seek(0)
    out.truncate()
    command.downgrade(config, "head:base", sql=True)
    down = out.getvalue()
    positions = [down.index(f"DROP TABLE {table};") for table in reversed(TABLES)]
    assert positions == sorted(positions)
    assert "DELETE FROM alembic_version" in down
    blocked.assert_not_called()
