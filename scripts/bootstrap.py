import argparse
import sys
import warnings
from getpass import GetPassWarning, getpass
from pathlib import Path

from alembic.config import Config
from alembic.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy import Connection, text

from app.db.seed_data import (
    AdminCredentials,
    SeedError,
    active_admin_id,
    initialize_data,
    verify_initial_data,
)
from app.db.session import configure_write_timeouts
from app.db.targets import UnsafeDatabaseTarget, load_database_target

PROJECT_ROOT = Path(__file__).resolve().parents[1]


def require_head(connection: Connection) -> None:
    scripts = ScriptDirectory.from_config(Config(str(PROJECT_ROOT / "alembic.ini")))
    current = MigrationContext.configure(connection).get_current_heads()
    if current != (scripts.get_current_head(),):
        raise SeedError("Aplique as migrações até a revisão mais recente antes do bootstrap.")


def prompt_admin() -> AdminCredentials:
    if not sys.stdin.isatty():
        raise SeedError("Use um terminal interativo para informar a senha sem eco.")
    name = input("Nome do primeiro administrador: ")
    email = input("E-mail do primeiro administrador: ")
    with warnings.catch_warnings():
        warnings.simplefilter("error", GetPassWarning)
        password = getpass("Senha do primeiro administrador: ")
        confirmation = getpass("Confirme a senha: ")
    if password != confirmation:
        raise SeedError("As senhas não coincidem.")
    return AdminCredentials(name=name, email=email, password=password)


def run(verify_only: bool) -> str:
    target = load_database_target()
    try:
        with target.database.sessions() as session:
            connection = session.connection()
            connection.execute(text("SET TRANSACTION READ ONLY"))
            target.verify(connection)
            require_head(connection)
            if verify_only:
                verify_initial_data(session)
                return "Dados iniciais verificados."
            admin_exists = active_admin_id(session) is not None

        credentials = None if admin_exists else prompt_admin()
        with target.database.sessions.begin() as session:
            connection = session.connection()
            target.verify(connection)
            require_head(connection)
            configure_write_timeouts(session, target.database.settings)
            summary = initialize_data(session, credentials)
        return (
            f"Dados iniciais verificados. Admin criado: {int(summary.admin_created)}. "
            f"Categorias inseridas: {summary.categories_created}. "
            f"Políticas inseridas: {summary.policies_created}."
        )
    finally:
        target.database.dispose()


def main() -> int:
    parser = argparse.ArgumentParser(description="Inicializa ou verifica os dados de referência.")
    parser.add_argument(
        "--verify", action="store_true", help="Verifica os dados em modo de leitura."
    )
    args = parser.parse_args()
    try:
        print(run(args.verify))
    except (SeedError, UnsafeDatabaseTarget) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    except (KeyboardInterrupt, EOFError, GetPassWarning):
        print("Inicialização interrompida.", file=sys.stderr)
        return 1
    except Exception:
        print(
            "Falha de configuração ou de execução. Consulte o estado do ambiente.", file=sys.stderr
        )
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
