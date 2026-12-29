import argparse
import sys

from app.db.session import CommitOutcomeUnknownError
from app.db.targets import load_database_target
from app.services.login_attempt_retention import prune_attempts
from scripts.bootstrap import require_head


def run() -> int:
    target = load_database_target(expected_environment="test")
    try:
        target.require_reset_permission()
        with target.database.sessions() as session:
            connection = session.connection()
            target.verify(connection)
            require_head(connection)
            return prune_attempts(session, target.database.settings)
    finally:
        target.database.dispose()


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Remove tentativas de login vencidas no banco dedicado de testes."
    )
    parser.parse_args()
    try:
        removed = run()
    except CommitOutcomeUnknownError:
        print(
            "Resultado da manutenção indeterminado. Verifique o banco antes de repetir.",
            file=sys.stderr,
        )
        return 1
    except Exception:
        print(
            "Manutenção interrompida. Verifique o destino e a autorização de testes.",
            file=sys.stderr,
        )
        return 1
    print(f"Tentativas removidas: {removed}.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
