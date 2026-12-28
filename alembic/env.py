from alembic.util import CommandError
from sqlalchemy.exc import SQLAlchemyError

import app.models  # noqa: F401
from alembic import context
from app.db.base import Base
from app.db.index_comparison import include_object
from app.db.targets import UnsafeDatabaseTarget, load_database_target


def run_offline() -> None:
    context.configure(dialect_name="postgresql", target_metadata=Base.metadata, literal_binds=True)
    with context.begin_transaction():
        context.run_migrations()


def run_online() -> None:
    context.config.attributes["verified_test_reset"] = False
    try:
        target = load_database_target()
        try:
            with target.database.engine.connect() as connection:
                target.verify(connection)
                connection.rollback()
                if target.allow_reset:
                    target.require_reset_permission()
                    context.config.attributes["verified_test_reset"] = True
                context.configure(
                    connection=connection,
                    target_metadata=Base.metadata,
                    compare_server_default=True,
                    include_object=include_object,
                )
                with context.begin_transaction():
                    context.run_migrations()
        finally:
            context.config.attributes["verified_test_reset"] = False
            target.database.dispose()
    except UnsafeDatabaseTarget as exc:
        raise CommandError(str(exc)) from None
    except (ValueError, SQLAlchemyError):
        raise CommandError("Falha de configuração ou execução da migração PostgreSQL.") from None


if context.is_offline_mode():
    run_offline()
else:
    run_online()
