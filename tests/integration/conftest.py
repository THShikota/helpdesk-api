from collections.abc import Iterator
from pathlib import Path

import pytest
from alembic.config import Config
from alembic.migration import MigrationContext
from sqlalchemy import inspect, text

from alembic import command
from app.db.targets import DatabaseTarget, UnsafeDatabaseTarget, load_database_target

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
