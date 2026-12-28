"""Create tickets."""

import sqlalchemy as sa

from alembic import op
from app.db.migration import require_downgrade_permission

revision = "55348a70296f"
down_revision = "adce2059aebd"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "tickets",
        sa.Column("title", sa.String(length=150), nullable=False),
        sa.Column("description", sa.Text(), nullable=False),
        sa.Column("requester_id", sa.BigInteger(), nullable=False),
        sa.Column("assigned_agent_id", sa.BigInteger(), nullable=True),
        sa.Column("category_id", sa.BigInteger(), nullable=False),
        sa.Column(
            "status",
            sa.Enum(
                "OPEN",
                "IN_PROGRESS",
                "WAITING_REQUESTER",
                "RESOLVED",
                "CLOSED",
                "CANCELED",
                name="ticketstatus",
                native_enum=False,
                length=30,
            ),
            server_default="OPEN",
            nullable=False,
        ),
        sa.Column(
            "priority",
            sa.Enum(
                "LOW",
                "MEDIUM",
                "HIGH",
                "CRITICAL",
                name="ticketpriority",
                native_enum=False,
                length=10,
            ),
            nullable=False,
        ),
        sa.Column("resolution_description", sa.Text(), nullable=True),
        sa.Column("assigned_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("resolved_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("closed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("canceled_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("id", sa.BigInteger(), sa.Identity(always=True), nullable=False),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "(status = 'CANCELED') = (canceled_at IS NOT NULL)",
            name=op.f("ck_tickets_cancellation"),
        ),
        sa.CheckConstraint(
            "(status = 'CLOSED') = (closed_at IS NOT NULL)", name=op.f("ck_tickets_closure")
        ),
        sa.CheckConstraint(
            (
                "(status IN ('RESOLVED', 'CLOSED')) = (resolved_at IS"
                " NOT NULL) AND (resolved_at IS NULL) = (resolution_d"
                "escription IS NULL)"
            ),
            name=op.f("ck_tickets_resolution"),
        ),
        sa.CheckConstraint(
            (
                "char_length(description) BETWEEN 10 AND 5000 AND cha"
                "r_length(btrim(description, U&'\\0009\\000A\\000B\\000C\\"
                "000D\\0020\\0085\\00A0\\1680\\2000\\2001\\2002\\2003\\2004\\20"
                "05\\2006\\2007\\2008\\2009\\200A\\2028\\2029\\202F\\205F\\3000"
                "')) > 0"
            ),
            name=op.f("ck_tickets_description"),
        ),
        sa.CheckConstraint(
            (
                "char_length(title) BETWEEN 5 AND 150 AND char_length"
                "(btrim(title, U&'\\0009\\000A\\000B\\000C\\000D\\0020\\0085"
                "\\00A0\\1680\\2000\\2001\\2002\\2003\\2004\\2005\\2006\\2007\\2"
                "008\\2009\\200A\\2028\\2029\\202F\\205F\\3000')) > 0"
            ),
            name=op.f("ck_tickets_title"),
        ),
        sa.CheckConstraint(
            "priority IN ('LOW', 'MEDIUM', 'HIGH', 'CRITICAL')", name=op.f("ck_tickets_priority")
        ),
        sa.CheckConstraint(
            (
                "resolution_description IS NULL OR (char_length(resol"
                "ution_description) BETWEEN 10 AND 5000 AND char_leng"
                "th(btrim(resolution_description, U&'\\0009\\000A\\000B\\"
                "000C\\000D\\0020\\0085\\00A0\\1680\\2000\\2001\\2002\\2003\\20"
                "04\\2005\\2006\\2007\\2008\\2009\\200A\\2028\\2029\\202F\\205F"
                "\\3000')) > 0)"
            ),
            name=op.f("ck_tickets_resolution_description"),
        ),
        sa.CheckConstraint(
            (
                "status IN ('OPEN', 'IN_PROGRESS', 'WAITING_REQUESTER"
                "', 'RESOLVED', 'CLOSED', 'CANCELED')"
            ),
            name=op.f("ck_tickets_status"),
        ),
        sa.CheckConstraint(
            (
                "status NOT IN ('IN_PROGRESS', 'WAITING_REQUESTER') O"
                "R (assigned_agent_id IS NOT NULL AND started_at IS N"
                "OT NULL)"
            ),
            name=op.f("ck_tickets_active_assignee"),
        ),
        sa.CheckConstraint(
            "(assigned_agent_id IS NULL) = (assigned_at IS NULL)",
            name=op.f("ck_tickets_assignment"),
        ),
        sa.CheckConstraint(
            (
                "updated_at >= created_at AND (assigned_at IS NULL OR"
                " assigned_at >= created_at) AND (started_at IS NULL "
                "OR started_at >= created_at) AND (resolved_at IS NUL"
                "L OR resolved_at >= created_at) AND (closed_at IS NU"
                "LL OR closed_at >= resolved_at) AND (canceled_at IS "
                "NULL OR canceled_at >= created_at)"
            ),
            name=op.f("ck_tickets_timestamp_order"),
        ),
        sa.ForeignKeyConstraint(
            ["assigned_agent_id"],
            ["users.id"],
            name=op.f("fk_tickets_assigned_agent_id_users"),
            onupdate="RESTRICT",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["category_id"],
            ["categories.id"],
            name=op.f("fk_tickets_category_id_categories"),
            onupdate="RESTRICT",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["requester_id"],
            ["users.id"],
            name=op.f("fk_tickets_requester_id_users"),
            onupdate="RESTRICT",
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_tickets")),
    )
    op.create_index(
        "ix_tickets_agent_status", "tickets", ["assigned_agent_id", "status"], unique=False
    )
    op.create_index("ix_tickets_category_id", "tickets", ["category_id"], unique=False)
    op.create_index("ix_tickets_created_id", "tickets", ["created_at", "id"], unique=False)
    op.create_index(
        "ix_tickets_requester_created_id",
        "tickets",
        ["requester_id", "created_at", "id"],
        unique=False,
    )
    op.create_index(
        "ix_tickets_status_created_id", "tickets", ["status", "created_at", "id"], unique=False
    )


def downgrade() -> None:
    require_downgrade_permission()
    op.drop_table("tickets")
