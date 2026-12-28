""" ${message}

Revisão: ${up_revision}
Anterior: ${down_revision | comma,n}
"""
from typing import Sequence

from alembic import op
import sqlalchemy as sa
${imports if imports else ""}

from app.db.migration import require_downgrade_permission

revision: str = ${repr(up_revision)}
down_revision: str | Sequence[str] | None = ${repr(down_revision)}
branch_labels: str | Sequence[str] | None = ${repr(branch_labels)}
depends_on: str | Sequence[str] | None = ${repr(depends_on)}


def upgrade() -> None:
    ${upgrades if upgrades else "pass"}


def downgrade() -> None:
    require_downgrade_permission()
    ${downgrades if downgrades else "pass"}
