"""Create login_attempts."""

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op
from app.db.migration import require_downgrade_permission

revision = "e122a84473ac"
down_revision = "5bbec18b994f"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "login_attempts",
        sa.Column("account_key", sa.String(length=64), nullable=False),
        sa.Column("ip_address", postgresql.INET(), nullable=False),
        sa.Column("succeeded", sa.Boolean(), nullable=False),
        sa.Column("id", sa.BigInteger(), sa.Identity(always=True), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "account_key COLLATE \"C\" ~ '^[0-9a-f]{64}$'",
            name=op.f("ck_login_attempts_account_key"),
        ),
        sa.CheckConstraint(
            "masklen(ip_address) = CASE family(ip_address) WHEN 4 THEN 32 ELSE 128 END",
            name=op.f("ck_login_attempts_host_address"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_login_attempts")),
    )
    op.create_index(
        "ix_login_attempts_account_created",
        "login_attempts",
        ["account_key", "created_at"],
        unique=False,
    )
    op.create_index("ix_login_attempts_created_at", "login_attempts", ["created_at"], unique=False)
    op.create_index(
        "ix_login_attempts_ip_created", "login_attempts", ["ip_address", "created_at"], unique=False
    )


def downgrade() -> None:
    require_downgrade_permission()
    op.drop_table("login_attempts")
