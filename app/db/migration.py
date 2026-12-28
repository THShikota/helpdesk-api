from alembic.util import CommandError

from alembic import context


def require_downgrade_permission() -> None:
    if not context.is_offline_mode() and not context.config.attributes.get("verified_test_reset"):
        raise CommandError("Downgrade online exige destino de teste validado e autorizado.")
